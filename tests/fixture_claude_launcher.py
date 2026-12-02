"""Keep mover fixtures independent of a host-installed Claude executable."""

from pathlib import Path
import os
from unittest.mock import patch


def assume_claude_launcher(test_case, daemon, *, available=True):
    real_is_file = Path.is_file
    real_access = os.access

    def fixture_is_file(path):
        return available if str(path) == "/usr/bin/claude" else real_is_file(path)

    def fixture_access(path, mode, *args, **kwargs):
        return (available if str(path) == "/usr/bin/claude"
                else real_access(path, mode, *args, **kwargs))

    test_case.enterContext(patch.object(Path, "is_file", fixture_is_file))
    test_case.enterContext(patch.object(os, "access", fixture_access))
    test_case.enterContext(patch.object(
        daemon, "_claude_launch_binary_ready", return_value=available))
