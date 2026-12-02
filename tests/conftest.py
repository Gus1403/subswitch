"""Pytest session bootstrap: isolate delivery before collecting test modules."""

import os
import tempfile
import atexit
from pathlib import Path

os.environ["SUBSWITCH_TEST_SUITE"] = "1"
if not os.environ.get("SUBSWITCH_COORD_LOG"):
    _coord_dir = tempfile.TemporaryDirectory(prefix="subswitch-pytest-coord-")
    atexit.register(_coord_dir.cleanup)
    os.environ["SUBSWITCH_COORD_LOG"] = str(Path(_coord_dir.name) / "coord.log")

from tests.network_guard_bootstrap import install_test_network_guard


install_test_network_guard()
