#!/usr/bin/env python3
"""Run unittest names beneath the process-wide provider/delivery guard."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

def main(arguments):
    original_config_home = os.environ.get("SUBSWITCH_CONFIG_HOME")
    original_coord_log = os.environ.get("SUBSWITCH_COORD_LOG")
    original_test_marker = os.environ.get("SUBSWITCH_TEST_SUITE")
    with tempfile.TemporaryDirectory(prefix="subswitch-guarded-unittest-") as config_home:
        os.environ["SUBSWITCH_CONFIG_HOME"] = config_home
        os.environ["SUBSWITCH_COORD_LOG"] = str(Path(config_home) / "coord.log")
        os.environ["SUBSWITCH_TEST_SUITE"] = "1"
        try:
            from tests.network_guard_bootstrap import install_test_network_guard

            install_test_network_guard()
            if arguments and arguments[0] == "discover":
                program = unittest.main(
                    module=None, argv=[sys.argv[0]] + list(arguments), exit=False
                )
                return 0 if program.result.wasSuccessful() else 1
            shard = None
            if arguments[:1] == ["--shard"]:
                if len(arguments) != 3:
                    raise ValueError("--shard needs INDEX/TOTAL and one test file")
                index, total = (int(part) for part in arguments[1].split("/", 1))
                if total < 1 or not 0 <= index < total:
                    raise ValueError("invalid test shard")
                shard = (index, total)
                arguments = arguments[2:]
            names = [
                argument[:-3].replace("/", ".")
                if argument.endswith(".py") else argument
                for argument in arguments
            ]
            suite = unittest.defaultTestLoader.loadTestsFromNames(names)
            if shard is not None:
                def cases(group):
                    for item in group:
                        if isinstance(item, unittest.TestSuite):
                            yield from cases(item)
                        else:
                            yield item

                index, total = shard
                suite = unittest.TestSuite(
                    case for position, case in enumerate(cases(suite))
                    if position % total == index
                )
            result = unittest.TextTestRunner(verbosity=1).run(suite)
            return 0 if result.wasSuccessful() else 1
        finally:
            if original_config_home is None:
                os.environ.pop("SUBSWITCH_CONFIG_HOME", None)
            else:
                os.environ["SUBSWITCH_CONFIG_HOME"] = original_config_home
            if original_coord_log is None:
                os.environ.pop("SUBSWITCH_COORD_LOG", None)
            else:
                os.environ["SUBSWITCH_COORD_LOG"] = original_coord_log
            if original_test_marker is None:
                os.environ.pop("SUBSWITCH_TEST_SUITE", None)
            else:
                os.environ["SUBSWITCH_TEST_SUITE"] = original_test_marker


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
