#!/usr/bin/env python3
"""Read-only replay of persisted pane facts against persisted Claude usage."""

import collections
import json
from pathlib import Path
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "daemon"))
import subswitchd as daemon


def main():
    root = Path.home() / ".config" / "subswitch"
    state = json.loads((root / "state.json").read_text())
    config = json.loads((root / "config.json").read_text())["claude"]
    snapshot = daemon._persisted_provider_snapshot(state, "claude", "")
    current = set((state.get("claudePaneScan") or {}).get("panes") or ())
    entries = []
    for pane, record in (state.get("claudePanes") or {}).items():
        if not isinstance(record, dict):
            continue
        entries.append({
            "pane": pane,
            "home": record.get("boundHome") or record.get("wallHome") or "",
            "session": "",  # names are not retained in claudePanes
            "sessionId": record.get("sessionId") or record.get("wallSessionId") or "",
            "agentPid": record.get("wallAgentPid") or "",
            "screenCapture": "",  # captures are intentionally not persisted
            "model": record.get("lastFooterModelRaw") or record.get("lastFooterModel") or "",
            "wallStatus": record.get("wallStatus") or "",
            "authDead": False,
            "waitingOnTool": bool(record.get("pendingBusy")),
            "resumeInventory": {},  # live process receipts are not persisted
        })
    decisions = daemon._one_decision_shadow(entries, snapshot, config, state, time.time())
    all_counts = collections.Counter(item.action + ":" + item.reason
                                     for item in decisions.values())
    current_counts = collections.Counter(item.action + ":" + item.reason
                                         for pane, item in decisions.items() if pane in current)
    print("recorded=%d evaluated=%d current_scan=%d" %
          (len(entries), len(decisions), len(current)))
    print("all=" + json.dumps(dict(sorted(all_counts.items())), sort_keys=True))
    print("current_scan=" + json.dumps(dict(sorted(current_counts.items())), sort_keys=True))
    print("limitations: persisted records have no capture, process status, or session name; "
          "unknown fields stay unknown")


if __name__ == "__main__":
    main()
