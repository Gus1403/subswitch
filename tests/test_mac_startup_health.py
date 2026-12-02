"""Incident 1922: startup/control writes cannot claim collection progress."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from tests.test_mac_health import mac_health


class MacStartupHealthTests(unittest.TestCase):
    def test_startup_stays_stale_until_collection_publishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "state.json"
            state = {"updatedAt": 1000, "daemonRuntime": {
                "startedAt": 2000, "probeBootstrapPending": True}}
            path.write_text(json.dumps(state))
            os.utime(path, (2000, 2000))
            with patch.object(mac_health, "dispatch", return_value=0):
                self.assertEqual(1, mac_health.run(root, 2002))
                stale = json.loads((root / "health-report.json").read_text())
                self.assertEqual(["tick-stale"], [x["kind"] for x in stale["issues"]])
                # Even a long-lived startup must not erase the missing tick.
                self.assertEqual(1, mac_health.run(root, 2400))
                self.assertEqual(1, len(list((root / "health-retained").glob("*.json"))))
                state["updatedAt"] = 2441
                state["daemonRuntime"]["probeBootstrapPending"] = False
                path.write_text(json.dumps(state))
                self.assertEqual(0, mac_health.run(root, 2442))
                fresh = json.loads((root / "health-report.json").read_text())
                self.assertTrue(fresh["healthy"])
                self.assertEqual([], fresh["issues"])
                self.assertEqual(2, len(list((root / "health-retained").glob("*.json"))))
