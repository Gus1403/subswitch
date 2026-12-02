#!/usr/bin/env python3
"""Offline Claude tick-path profile using copies of local state and config.

Only synthetic panes and credential-free fake homes reach the daemon helpers.
The live JSON files are copied into an isolated SUBSWITCH_CONFIG_HOME.
"""
import argparse
import copy
import cProfile
import hashlib
import io
import json
import os
from pathlib import Path
import pstats
import shutil
import subprocess
import sys
import tempfile
import time
import types
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "daemon"))

UUID = "123e4567-b68c-4ce8-803c-1ce8a1cf4809"


def fleet(tmp):
    source = Path.home() / ".config" / "subswitch"
    for name in ("state.json", "config.json"):
        shutil.copy2(source / name, tmp / name)
    os.environ["SUBSWITCH_CONFIG_HOME"] = str(tmp)
    os.environ["SUBSWITCH_NETWORK_GUARD"] = "1"
    os.environ["SUBSWITCH_TEST_SUITE"] = "1"
    from tests.network_guard_bootstrap import install_test_network_guard
    install_test_network_guard()
    global d, IDLE
    import subswitchd as d
    from tests.test_weekly_wall_moves_1110 import IDLE
    state = json.loads((tmp / "state.json").read_text())
    config = json.loads((tmp / "config.json").read_text())
    homes = []
    for index in range(max(3, len((config.get("claude") or {}).get("homes") or []))):
        home = tmp / f"fake-claude-{index}"
        home.mkdir()
        (home / ".claude.json").write_text('{"hasCompletedOnboarding":true}')
        (home / "settings.json").write_text('{"permissions":{"allow":[]}}')
        homes.append(str(home))
    records = list((state.get("claudePanes") or {}).items())
    if not records:
        records = [(f"%{i}", {}) for i in range(80)]
    records = (records * (80 // len(records) + 1))[:max(80, len(records))]
    inventory = {}
    panes = []
    captures = [IDLE, "❯ draft\n  Opus 5.5", "You've hit your limit · resets in 2h\n❯ \n  Opus 5.5", "Working…\n❯ \n  Opus 5.5"]
    for index, (pane, record) in enumerate(records):
        pid = str(10000 + index)
        session_id = str(record.get("sessionId") or record.get("wallSessionId") or UUID)
        inventory[pid] = {"sessionRecord": {"pid": pid, "status": "idle" if index % 4 < 3 else "busy"}}
        panes.append({"pane": f"%{index + 1}", "home": homes[index % len(homes)],
                      "agentPid": pid, "sessionId": session_id,
                      "session": f"fleet-{index}", "model": "claude-opus-5-5",
                      "screenCapture": captures[index % 4], "resumeInventory": inventory,
                      "wallStatus": "weekly" if index % 4 == 2 else "",
                      "agentStartEpoch": time.time() - 3600})
    return state, config, homes, panes


def run_once(state, homes, panes, adapter=None, legacy_classification=False):
    now = 1_800_000_000.0
    snapshot = d.ProviderSnapshot("claude", "", tuple())
    config = {"homes": homes, "watcher": {"oneDecisionMode": "enforce"}}
    def account(_state, _snapshot, _config, home, _now, model=""):
        return d.ClaudeAccountState(home != homes[0], now + 7200 if home == homes[0] else None,
                                    "account", "fixture")
    def windows(_snapshot, _config, home, _now):
        return {"sevenday": d.Window("sevenday", 100 if home == homes[0] else 20,
                                      d.WindowKind.WEEKLY, now + 7200)}
    class Log:
        def write(self, *_args, **_kwargs):
            pass
    with patch.object(d, "resolve_claude_homes", return_value=homes), \
         patch.object(d, "adapt_claude_panes", adapter or d.adapt_claude_panes), \
         patch.object(d, "_lifecycle_active_owners", return_value=set()), \
         patch.object(d, "claude_account_state", side_effect=account), \
         patch.object(d, "_claude_fresh_slot_windows", side_effect=windows), \
         patch.object(d, "_claude_target_reserved", return_value=False), \
         patch.object(d, "_claude_home_login_dead", return_value=False), \
         patch.object(d, "_start_claude_inplace_move", return_value=True):
        # Scan classification is needed for wall evidence and nudge handling.
        # Its quiet-prompt fact is handed to the one-decision adapter.
        for entry in panes:
            capture = entry["screenCapture"]
            walked = d._claude_tui_status_walk(capture.splitlines())
            entry["quietPrompt"] = bool(walked.prompt_index is not None
                                        and walked.spinner_index is None
                                        and d.PANE_IDLE_PROMPT_RE.fullmatch(walked.prompt))
            d._claude_visible_wall_match(capture)
            if legacy_classification:
                d._claude_wall_match(capture)
                d._claude_inplace_draft(capture)
        decisions = d._one_decision_shadow(panes, snapshot, config, state, now)
        d._execute_one_decision_moves(panes, decisions, config, snapshot, state, now,
                                      Log(), lambda: {}, time.monotonic())
    return decisions


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--iterations", type=int, default=3)
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--check-equivalence", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="subswitch-r6c-profile-") as root:
        tmp = Path(root)
        state, config, homes, panes = fleet(tmp)
        baseline_adapter = None
        if args.baseline or args.check_equivalence:
            source = subprocess.check_output(
                ["git", "show", "91d1348:daemon/claude_decide.py"], cwd=ROOT,
                text=True)
            baseline = types.ModuleType("claude_decide_r6b")
            exec(compile(source, "claude_decide_r6b.py", "exec"), baseline.__dict__)
            baseline_adapter = baseline.adapt_claude_panes
        if args.check_equivalence:
            before = run_once(copy.deepcopy(state), homes, copy.deepcopy(panes),
                              baseline_adapter, legacy_classification=True)
            after = run_once(copy.deepcopy(state), homes, copy.deepcopy(panes))
            assert before == after, [(pane, before[pane], after[pane])
                                     for pane in before if before[pane] != after[pane]][:10]
            print(f"equivalence=OK panes={len(before)} exact_Decision_match=True")
        profiler = cProfile.Profile()
        start = time.perf_counter()
        profiler.enable()
        decisions = None
        for _ in range(args.iterations):
            decisions = run_once(state, homes, panes,
                                 baseline_adapter if args.baseline else None,
                                 legacy_classification=args.baseline)
        profiler.disable()
        elapsed = time.perf_counter() - start
        print(f"fleet={len(panes)} homes={len(homes)} iterations={args.iterations} wall={elapsed:.3f}s decisions={len(decisions)}")
        stream = io.StringIO()
        pstats.Stats(profiler, stream=stream).strip_dirs().sort_stats("cumulative").print_stats(25)
        print(stream.getvalue())
        signatures = {k: (v.action, v.reason,
                          Path(v.target_home).name if v.target_home else "", v.kind,
                          v.handoff, v.model_override, v.reset_at)
                      for k, v in decisions.items()}
        digest = hashlib.sha256(json.dumps(signatures, sort_keys=True).encode()).hexdigest()
        print("decision_sha256=" + digest)


if __name__ == "__main__":
    main()
