"""Import the requested daemon as a module for the real tick profiler."""

import sys
from pathlib import Path

source = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(source / "daemon"))
import subswitchd

raise SystemExit(subswitchd.main(["--once", "--dry-run"]))
