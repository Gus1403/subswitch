"""Offline evidence for bounded engineering escalation delivery."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from daemon.health import run


class EscalationDeliveryTests(unittest.TestCase):
    def _owner(self, root: Path) -> Path:
        owner = root / "engineering" / "owner.json"
        owner.parent.mkdir()
        owner.write_text(json.dumps({
            "outageId": "engineering-unresolved",
            "status": "escalation-required",
            "attempt": 3,
            "answer": str(root / "engineering" / "attempt-3" / "answer.txt"),
        }))
        return owner

    def test_capped_owner_makes_dispatch_failure_unhealthy_and_actionable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            now = 1000.0
            (root / "state.json").write_text(json.dumps({"updatedAt": now}))
            owner = self._owner(root)

            class Result:
                returncode = 75

            with patch("daemon.health.subprocess.run", return_value=Result()):
                report = run(root, now, "/fixed/incident-agent")

            self.assertFalse(report["healthy"])
            self.assertEqual(75, report["dispatchExit"])
            self.assertEqual({
                "status": "escalation-required",
                "attempt": 3,
                "owner": str(owner),
            }, report["engineeringEscalation"])
            self.assertEqual(report, json.loads((root / "health-report.json").read_text()))

    def test_empty_current_health_can_resolve_the_existing_capped_owner(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            now = 1000.0
            (root / "state.json").write_text(json.dumps({"updatedAt": now}))
            owner = self._owner(root)

            class Result:
                returncode = 0

            def resolve_current_report(arguments, **_kwargs):
                self.assertEqual([], json.loads(Path(arguments[1]).read_text())["issues"])
                record = json.loads(owner.read_text())
                record["status"] = "resolved"
                owner.write_text(json.dumps(record))
                return Result()

            with patch("daemon.health.subprocess.run", side_effect=resolve_current_report):
                report = run(root, now, "/fixed/incident-agent")

            self.assertTrue(report["healthy"])
            self.assertNotIn("engineeringEscalation", report)

    def test_rollout_cap_is_published_separately_from_runtime_owner(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "state.json").write_text(json.dumps({"updatedAt": 1000.0}))
            owner = self._owner(root)
            rollout = root / "engineering-rollout" / "owner.json"
            rollout.parent.mkdir()
            rollout.write_text(owner.read_text())
            with patch("daemon.health.subprocess.run", return_value=subprocess.CompletedProcess([], 75)):
                report = run(root, 1000.0, "/fixed/incident-agent")
            self.assertEqual([str(owner), str(rollout)],
                [item["owner"] for item in report["engineeringEscalations"]])

    def test_heartbeat_retries_failed_escalation_alert_then_dedupes_delivery(self):
        repo = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bin_dir = root / "bin"
            config = root / "config"
            bin_dir.mkdir()
            config.mkdir()
            now = time.time()
            (config / "state.json").write_text(json.dumps({"updatedAt": now}))
            self._owner(config)
            scripts = {
                "systemctl": """#!/usr/bin/env bash
if [[ \"$*\" == *\"is-active\"* ]]; then exit 0; fi
printf 'ActiveState=active\\nSubState=running\\nExecMainStatus=0\\n'
""",
                "journalctl": "#!/usr/bin/env bash\nprintf 'subswitchd: healthy\\n'\n",
                "incident-agent": "#!/usr/bin/env bash\nexit 75\n",
                "fail-alert": "#!/usr/bin/env bash\nexit 1\n",
            }
            for name, source in scripts.items():
                script = bin_dir / name
                script.write_text(source)
                script.chmod(0o700)
            delivery_log = root / "deliveries.log"
            base_environment = {
                **os.environ,
                "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
                "SUBSWITCH_CONFIG_HOME": str(config),
                "SUBSWITCH_ENGINEERING_COMMAND": str(bin_dir / "incident-agent"),
                "SUBSWITCH_TEST_DELIVERY_LOG": str(delivery_log),
            }

            failed = subprocess.run(
                ["bash", str(repo / "bin" / "heartbeat.sh")],
                env={**base_environment, "SUBSWITCH_ALERT_COMMAND": str(bin_dir / "fail-alert")},
                text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(0, failed.returncode)
            self.assertIn("alert command failed", failed.stderr)
            self.assertFalse((config / ".heartbeat-alerted").exists())

            # An initial generic incident alert must not suppress the later
            # capped-repair escalation for this same unresolved outage.
            (config / ".heartbeat-alerted").write_text("operational incident remains unresolved\n")
            alert = repo / "tests" / "fake-delivery-bin" / "forge-alert"
            delivered = subprocess.run(
                ["bash", str(repo / "bin" / "heartbeat.sh")],
                env={**base_environment, "SUBSWITCH_ALERT_COMMAND": str(alert)},
                text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(0, delivered.returncode)
            self.assertEqual(1, len(delivery_log.read_text().splitlines()))
            marker = (config / ".heartbeat-alerted").read_text()
            self.assertIn("engineering escalation required (attempt 3;", marker)
            report = json.loads((config / "health-report.json").read_text())
            self.assertEqual("escalation-required", report["engineeringEscalation"]["status"])

            duplicate = subprocess.run(
                ["bash", str(repo / "bin" / "heartbeat.sh")],
                env={**base_environment, "SUBSWITCH_ALERT_COMMAND": str(alert)},
                text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(0, duplicate.returncode)
            self.assertEqual(1, len(delivery_log.read_text().splitlines()))


if __name__ == "__main__":
    unittest.main()
