#!/usr/bin/env python3
"""Profile isolated dry-run daemon ticks against the shared transcript tree."""

import argparse
import json
import os
from pathlib import Path
import pstats
import shutil
import subprocess
import sys
import tempfile
import time


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--input-root", type=Path, default=Path.home() / ".config" / "subswitch")
    parser.add_argument("--ticks", type=int, default=3)
    args = parser.parse_args()
    original = args.input_root
    with tempfile.TemporaryDirectory(prefix="subswitch-r19-profile-") as root:
        isolated = Path(root)
        for name in ("state.json", "config.json"):
            shutil.copy2(original / name, isolated / name)
        state_path = isolated / "state.json"
        state = json.loads(state_path.read_text())
        state["limitsSeen"] = {}  # exercise first-install catch-up
        state_path.write_text(json.dumps(state))
        environment = dict(os.environ, SUBSWITCH_CONFIG_HOME=root,
                           SUBSWITCH_NETWORK_GUARD="1", PYTHONDONTWRITEBYTECODE="1")
        for index in range(args.ticks):
            profile = isolated / ("tick-%d.prof" % index)
            started = time.perf_counter()
            result = subprocess.run(
                [sys.executable, "-m", "cProfile", "-o", str(profile),
                 str(Path(__file__).with_name("profile_real_tick_worker_r19.py")),
                 str(args.source)],
                cwd=args.source, env=environment, capture_output=True, timeout=300,
            )
            elapsed = time.perf_counter() - started
            print("tick=%d phase=%s exit=%d wall=%.3fs stdout_bytes=%d stderr_bytes=%d" % (
                index + 1, "cold" if index == 0 else "warm", result.returncode,
                elapsed, len(result.stdout), len(result.stderr)), flush=True)
            if result.returncode or not result.stdout:
                return result.returncode or 1
            pstats.Stats(str(profile)).strip_dirs().sort_stats("cumulative").print_stats(25)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
