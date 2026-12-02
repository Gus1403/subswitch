#!/usr/bin/env python3
"""Summarise the daemon's persisted plan verdicts for doctor.sh.

Prints one line: VERDICT|excluded,accounts|per-account detail
  OK    — every account is on a paid plan
  FAIL  — at least one account is excluded from rotation as downgraded
  SKIP  — no verdicts recorded yet (fresh install, or planGuard disabled)

Kept as its own file rather than an inline heredoc so the quoting is legible
and testable.
"""

import json
import os
import sys


def main() -> int:
    config_dir = sys.argv[1] if len(sys.argv) > 1 else ""
    path = os.path.join(config_dir, "state.json")
    try:
        with open(path, encoding="utf-8") as handle:
            verdicts = (json.load(handle) or {}).get("planVerdicts") or {}
    except (OSError, ValueError, TypeError):
        print("SKIP||no state yet")
        return 0
    if not isinstance(verdicts, dict) or not verdicts:
        print("SKIP||no plan verdicts recorded yet")
        return 0

    downgraded = []
    unknown = []
    rows = []
    for key, entry in sorted(verdicts.items()):
        if not isinstance(entry, dict):
            entry = {}
        verdict = str(entry.get("verdict") or "unknown")
        # keys are "claude|<slot>|<email>" or "codex|<home path>"
        label = os.path.basename(str(key).split("|")[-1]) or str(key)
        rows.append("%s=%s" % (label, verdict))
        if verdict == "downgraded":
            downgraded.append(label)
        elif verdict != "usable":
            # Reported, not hidden: an unverifiable plan means the guard is not
            # actually protecting that account.
            unknown.append(label)
    if downgraded:
        print("FAIL|%s|%s" % (",".join(downgraded), " ".join(rows)))
    elif unknown:
        print("WARN|%s|%s" % (",".join(unknown), " ".join(rows)))
    else:
        print("OK||%s" % " ".join(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
