"""The one-decision contract for Claude live panes."""

from dataclasses import replace
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
from claude_moves import AccountState, MovePolicy, PaneFacts, decide_claude_pane


NOW = 1_800_000_000.0
POLICY = MovePolicy(NOW)
SOURCE = AccountState("source", account_id="a", usable=True, scope="account",
                      headroom=70, fable_headroom=70)
PEER = AccountState("peer", account_id="b", usable=True, scope="account",
                    headroom=65, fable_headroom=65)
OTHER = AccountState("other", account_id="c", usable=True, scope="account",
                     headroom=80, fable_headroom=80)
PANE = PaneFacts("%1", "source", model="claude-opus-5-5", status="idle", account_id="a")


class OneDecisionTable(unittest.TestCase):
    def test_decision_matrix(self):
        # Each row states the observable outcome; no daemon predicate is reused
        # to manufacture an expected answer.
        rows = []
        for scope, source in (
            ("weekly", replace(SOURCE, usable=False, scope="account", blocked_until=NOW + 7200)),
            ("login", replace(SOURCE, usable=False, scope="login", logged_in=False)),
            ("fable", replace(SOURCE, usable=False, scope="model:fable",
                              blocked_until=NOW + 7200, switch_model_usable=True)),
        ):
            for status in ("idle", "busy", "working"):
                for draft in ("", "x"):
                    expected = "refuse" if draft else (
                        "switch_model" if scope == "fable" else "move")
                    rows.append((f"stuck {scope} {status} draft={bool(draft)}",
                                 {"status": status, "draft": draft, "last_rejected": True,
                                  "model": "claude-fable-5-2" if scope == "fable" else PANE.model},
                                 {"source": source}, expected,
                                 "other" if expected == "move" else ""))
        rows += [
            ("weekly wall with usage dialog", {"last_rejected": True, "dialog": "usage-limit"},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "move", "other"),
            ("monthly spend dialog", {"last_rejected": True, "dialog": "monthly-spend"},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "move", "other"),
            ("banner scrolled away", {"last_rejected": True},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "move", "other"),
            ("one char draft kept", {"last_rejected": True, "draft": "x"},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "refuse", ""),
            ("multiline draft cannot be restored exactly", {"last_rejected": True,
             "draft": "first\nsecond"},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "refuse", ""),
            ("replayed banner after move", {}, {}, "stay", ""),
            ("unresolved source home", {"home": ""}, {}, "stay", ""),
            ("unresolved source with another holder", {"home": "",
             "other_live_holder": True}, {}, "refuse", ""),
            ("unknown dialog", {"last_rejected": True, "dialog": "other"},
             {"source": replace(SOURCE, usable=False)}, "refuse", ""),
            ("usage dialog requires more than Escape", {"last_rejected": True,
             "dialog": "usage-limit", "escape_only": False},
             {"source": replace(SOURCE, usable=False)}, "refuse", ""),
            ("spend dialog requires more than Escape", {"last_rejected": True,
             "dialog": "monthly-spend", "escape_only": False},
             {"source": replace(SOURCE, usable=False)}, "refuse", ""),
            ("healthy busy", {"status": "busy"}, {}, "stay", ""),
            ("healthy tool", {"tool_running": True}, {}, "stay", ""),
            ("healthy background", {"background_work": True}, {}, "stay", ""),
            ("healthy draft", {"draft": "draft"}, {}, "stay", ""),
            ("healthy ambiguous draft", {"draft_ambiguous": True}, {}, "stay", ""),
            ("blocked idle with no rejection", {"cannot_work": True},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "move", "other"),
            ("blocked busy can still work", {"status": "busy"},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "refuse", ""),
            ("blocked busy cannot work", {"status": "busy", "cannot_work": True},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "move", "other"),
            ("blocked idle background remains protected", {"cannot_work": True,
             "background_work": True},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "stay", ""),
            ("rejected turn with running background gets handoff",
             {"last_rejected": True, "background_work": True},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "move", "other"),
            ("visible spinner protects a rejected turn",
             {"last_rejected": True, "working_spinner": True},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "refuse", ""),
            ("blocked idle draft cannot work", {"cannot_work": True, "draft": "x"},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "refuse", ""),
            ("idle evacuation draft", {"draft": "x"},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "stay", ""),
            ("idle evacuation background", {"background_work": True},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "stay", ""),
            ("idle evacuation open usage dialog", {"dialog": "usage-limit"},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "stay", ""),
            ("idle evacuation open spend dialog", {"dialog": "monthly-spend"},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "stay", ""),
            ("idle blocked long enough", {},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "move", "other"),
            ("idle blocked near reset", {},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 600)}, "stay", ""),
            ("idle blocked unknown reset", {},
             {"source": replace(SOURCE, usable=False, blocked_until=None)}, "move", "other"),
            ("unmanaged idle", {}, {"source": replace(SOURCE, managed=False)}, "move", "other"),
            ("login dead idle", {}, {"source": replace(SOURCE, logged_in=False)}, "move", "other"),
            ("unmanaged busy", {"status": "busy"},
             {"source": replace(SOURCE, managed=False)}, "refuse", ""),
            ("login dead busy", {"status": "busy"},
             {"source": replace(SOURCE, logged_in=False)}, "refuse", ""),
            ("other live UUID holder", {"last_rejected": True,
             "other_live_holder": True},
             {"source": replace(SOURCE, usable=False)}, "refuse", ""),
            ("other holder overrides idle draft", {"draft": "x",
             "other_live_holder": True},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)},
             "refuse", ""),
            ("lifecycle healthy", {"lifecycle_owned": True}, {}, "stay", ""),
            ("lifecycle exhausted", {"lifecycle_owned": True, "last_rejected": True},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200)}, "move", "other"),
            ("lifecycle dead login", {"lifecycle_owned": True, "cannot_work": True},
             {"source": replace(SOURCE, usable=False, scope="login", logged_in=False)}, "move", "other"),
            ("lifecycle idle dead login", {"lifecycle_owned": True},
             {"source": replace(SOURCE, usable=False, scope="login", logged_in=False)}, "move", "other"),
            ("lifecycle idle exhausted", {"lifecycle_owned": True},
             {"source": replace(SOURCE, usable=False, scope="account",
                                blocked_until=NOW + 7200)}, "move", "other"),
            ("lifecycle model wall", {"lifecycle_owned": True, "last_rejected": True,
             "model": "claude-fable-5-2"},
             {"source": replace(SOURCE, usable=False, scope="model:fable",
                                switch_model_usable=True)}, "stay", ""),
            ("no target", {"last_rejected": True},
             {"source": replace(SOURCE, usable=False, blocked_until=NOW + 7200),
              "peer": replace(PEER, usable=False), "other": replace(OTHER, logged_in=False)},
             "stay", ""),
            ("target unknown capacity", {"last_rejected": True},
             {"source": replace(SOURCE, usable=False),
              "peer": replace(PEER, usable=None), "other": replace(OTHER, usable=None)},
             "stay", ""),
            ("target unmanaged", {"last_rejected": True},
             {"source": replace(SOURCE, usable=False),
              "peer": replace(PEER, managed=False), "other": replace(OTHER, managed=False)},
             "stay", ""),
            ("target login dead", {"last_rejected": True},
             {"source": replace(SOURCE, usable=False),
              "peer": replace(PEER, logged_in=False), "other": replace(OTHER, logged_in=False)},
             "stay", ""),
            ("target Fable floor", {"last_rejected": True, "model": "claude-fable-5-2"},
             {"source": replace(SOURCE, usable=False),
              "peer": replace(PEER, fable_headroom=5),
              "other": replace(OTHER, fable_headroom=10)}, "stay", ""),
            ("same identity other home first", {},
             {"source": replace(SOURCE, managed=False),
              "peer": replace(PEER, account_id="a")}, "move", "peer"),
            ("unknown identity uses headroom", {"account_id": ""},
             {"source": replace(SOURCE, managed=False),
              "peer": replace(PEER, account_id="a")}, "move", "other"),
            ("highest headroom otherwise", {"last_rejected": True},
             {"source": replace(SOURCE, usable=False)}, "move", "other"),
            ("failed preferred target selects next home", {"last_rejected": True,
             "recent_failed_targets": ("other",)},
             {"source": replace(SOURCE, usable=False)}, "move", "peer"),
            ("all failed targets stay", {"last_rejected": True,
             "recent_failed_targets": ("other", "peer")},
             {"source": replace(SOURCE, usable=False)}, "stay", ""),
            ("unready target is not capacity", {"last_rejected": True},
             {"source": replace(SOURCE, usable=False),
              "other": replace(OTHER, launch_ready=False)}, "move", "peer"),
            ("dead pane belongs to classic recovery", {"pane_dead": True,
             "last_rejected": True},
             {"source": replace(SOURCE, usable=False)}, "stay", ""),
            ("Fable bottleneck headroom wins", {"last_rejected": True,
             "model": "claude-fable-5-2"},
             {"source": replace(SOURCE, usable=False),
              "peer": replace(PEER, headroom=50, fable_headroom=55),
              "other": replace(OTHER, headroom=10, fable_headroom=90)}, "move", "peer"),
        ]
        self.assertGreaterEqual(len(rows), 40)
        for name, fields, changes, action, target in rows:
            with self.subTest(name):
                accounts = {"source": SOURCE, "peer": PEER, "other": OTHER}
                accounts.update(changes)
                result = decide_claude_pane(replace(PANE, **fields), accounts, POLICY)
                self.assertEqual((action, target), (result.action, result.target_home))
                if action == "move":
                    stuck = result.kind == "stuck"
                    self.assertEqual(stuck, result.handoff)
                if name in ("lifecycle idle dead login", "lifecycle idle exhausted"):
                    self.assertEqual("idle", result.kind)
                if name == "no target":
                    self.assertEqual(NOW + 7200, result.reset_at)
                if name == "unresolved source home":
                    self.assertEqual("unknown-home", result.reason)
                if action == "switch_model":
                    self.assertEqual(POLICY.model_switch_target, result.model_override)


if __name__ == "__main__":
    unittest.main()
