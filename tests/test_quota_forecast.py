"""Forecast and alert behavior at the state and delivery boundaries."""

import contextlib
from datetime import datetime, timezone
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / "bin/quota-forecast"
loader = importlib.machinery.SourceFileLoader("quota_forecast", str(SOURCE))
spec = importlib.util.spec_from_loader(loader.name, loader)
forecast = importlib.util.module_from_spec(spec)
loader.exec_module(forecast)
READ_INPUTS = forecast.read_inputs
NOW = datetime(2026, 11, 19, 12, tzinfo=timezone.utc).timestamp()


def claude(number, pct, reset, status="ok"):
    return {"number": number, "email": f"account{number}@example.test", "organizationUuid": f"org{number}",
            "usageStatus": status, "usage": {"sevenDay": {"pct": pct, "resetsAt": reset}}}


class QuotaForecastTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.patchers = [patch.object(forecast, "STATE_DIR", root),
                         patch.object(forecast, "HISTORY", root / "quota-forecast.jsonl"),
                         patch.object(forecast, "RECEIPTS", root / "quota-forecast-alerts.json"),
                         patch.object(forecast.time, "time", return_value=NOW)]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.roster = {"activeAccountNumber": 1, "accounts": [claude(1, 50, NOW + 30 * forecast.HOUR)]}
        self.state = {"codexIdentities": {}, "snapshots": {"codex": {"accounts": []}}}
        self.delivery = []
        def fake_run(argv, **kwargs):
            self.delivery.append(argv)
            return None
        patcher = patch.object(forecast.subprocess, "run", side_effect=fake_run)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(forecast, "read_inputs", side_effect=lambda read_only=False: (self.state, self.roster))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.seed_history(10)

    def seed_history(self, rate):
        rows = [{"timestamp": NOW - forecast.HOUR, "provider": "Claude", "account": "Claude account1@", "pct": 50 - rate},
                {"timestamp": NOW, "provider": "Claude", "account": "Claude account1@", "pct": 50}]
        forecast.HISTORY.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def run_forecast(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(0, forecast.main(list(args)))
        return output.getvalue()

    def test_no_gap_sends_nothing(self):
        self.seed_history(1)
        output = self.run_forecast()
        self.assertIn("no predicted gap", output)
        self.assertEqual([], self.delivery)

    def test_gap_in_ten_hours_sends_once_and_repeat_dedupes(self):
        self.roster["accounts"][0]["usage"]["sevenDay"]["pct"] = 50
        self.seed_history(5)
        first = self.run_forecast()
        self.assertIn("alert sent", first)
        self.assertEqual(2, len(self.delivery))  # WhatsApp and coordinator feed
        self.assertIn("may run out of quota", self.delivery[0][1])
        second = self.run_forecast()
        self.assertIn("alert deduped", second)
        self.assertEqual(2, len(self.delivery))
        self.assertEqual(1, len(json.loads(forecast.RECEIPTS.read_text())["sent"]))

    def test_reset_of_other_account_bridges_exhaustion(self):
        self.roster["accounts"].append(claude(2, 100, NOW + 5 * forecast.HOUR))
        self.seed_history(5)
        self.assertIn("no predicted gap", self.run_forecast())
        self.assertEqual([], self.delivery)

    def test_dead_login_is_unavailable_even_with_reported_quota(self):
        self.roster["accounts"].append(claude(2, 0, NOW + 20 * forecast.HOUR, status="missing-access-token"))
        self.seed_history(5)
        self.assertIn("alert sent", self.run_forecast())
        self.assertEqual(2, len(self.delivery))

    def test_history_ignores_reset_and_sums_positive_account_deltas(self):
        rows = []
        for label, points in (("A", [70, 5, 9]), ("B", [10, 13, 17])):
            for hour, pct in enumerate(points):
                rows.append({"timestamp": NOW - (2 - hour) * forecast.HOUR,
                             "provider": "Claude", "account": label, "pct": pct})
        self.assertAlmostEqual(5.5, forecast.burn_rates(rows)["Claude"])

    def test_reset_timestamps_jittering_by_microseconds_still_count_burn(self):
        # Live 2026-11-19: Claude resetsAt carries different microseconds on
        # every read ("…13:00:00.489859Z" vs "…13:00:00.445932Z"); the exact
        # string comparison discarded every delta and reported burn 0.
        rows = []
        for hour, (pct, micro) in enumerate(((35, "489859"), (42, "445932"), (53, "102030"))):
            rows.append({"timestamp": NOW - (2 - hour) * forecast.HOUR,
                         "provider": "Claude", "account": "gmail", "pct": pct,
                         "resets_at": "2026-11-25T13:00:00.%sZ" % micro})
        self.assertAlmostEqual(9.0, forecast.burn_rates(rows)["Claude"])

    def test_status_and_dry_run_do_not_write_or_send(self):
        self.seed_history(5)
        before = forecast.HISTORY.read_text()
        self.assertIn("Claude account1@: empty", self.run_forecast("--status"))
        self.assertIn("gap", self.run_forecast("--dry-run"))
        self.assertEqual(before, forecast.HISTORY.read_text())
        self.assertEqual([], self.delivery)

    def test_status_reads_roster_from_isolated_host_copy(self):
        (forecast.STATE_DIR / "state.json").write_text(json.dumps(self.state))
        (forecast.STATE_DIR / "config.json").write_text("{}")
        def read_roster(argv, **kwargs):
            self.assertEqual([str(forecast.ROOT / "bin/cswap"), "roster", "--json"], argv)
            temp = Path(kwargs["env"]["SUBSWITCH_CONFIG_HOME"])
            self.assertNotEqual(forecast.STATE_DIR, temp)
            self.assertEqual("1", kwargs["env"]["SUBSWITCH_NETWORK_GUARD"])
            self.assertTrue((temp / "state.json").is_file())
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.roster))
        with patch.object(forecast, "read_inputs", side_effect=READ_INPUTS), \
                patch.object(forecast.subprocess, "run", side_effect=read_roster):
            state, roster = forecast.read_inputs(True)
        self.assertEqual(self.state, state)
        self.assertEqual(self.roster, roster)

    def test_codex_duplicate_identity_counts_once_and_blocked_is_unavailable(self):
        self.state["codexIdentities"] = {"/tmp/.codex": {"accountId": "same", "email": "owner@example.com"},
                                         "/tmp/.codex-2": {"accountId": "same", "email": "owner@example.com"}}
        self.state["snapshots"]["codex"]["accounts"] = [
            {"account_id": "/tmp/.codex", "credential_usable": True,
             "windows": [{"name": "weekly", "used_percent": 80, "resets_at": NOW + 25 * forecast.HOUR}]},
            {"account_id": "/tmp/.codex-2", "credential_usable": True,
             "windows": [{"name": "weekly", "used_percent": 0, "resets_at": NOW + 25 * forecast.HOUR}]},
        ]
        accounts = forecast.accounts_from(self.state, self.roster)["Codex"]
        self.assertEqual(1, len(accounts))
        self.assertEqual(80, next(iter(accounts.values()))["pct"])
        self.assertEqual("Codex owner@", next(iter(accounts.values()))["label"])
        self.state["snapshots"]["codex"]["accounts"].pop()
        self.state["snapshots"]["codex"]["accounts"][0]["blocked"] = True
        accounts = forecast.accounts_from(self.state, self.roster)["Codex"]
        self.assertTrue(next(iter(accounts.values()))["usable"])
        self.assertEqual(100, next(iter(accounts.values()))["pct"])

    def test_exhausted_weekly_window_has_gap_even_without_burn_history(self):
        self.roster["accounts"] = [claude(1, 100, NOW + 7 * forecast.HOUR)]
        forecast.HISTORY.unlink()
        self.assertIn("alert sent", self.run_forecast())
        self.assertEqual(2, len(self.delivery))

    def test_codex_notice_says_reset_credits_are_automatic(self):
        text = forecast.alert_text("Codex", (NOW + 10 * forecast.HOUR, NOW + 12 * forecast.HOUR),
                                   {"one": {"label": "Codex owner@", "usable": True,
                                            "reset": NOW + 12 * forecast.HOUR}})
        self.assertIn("may run out of quota", text)

    def test_coordinator_feed_uses_only_local_account_label(self):
        accounts = forecast.accounts_from(self.state, self.roster)["Claude"]
        forecast.send_alerts("Claude", (NOW + forecast.HOUR, NOW + 2 * forecast.HOUR),
                             accounts, NOW, {"sent": []})
        self.assertIn("Claude account1@", self.delivery[1][1])
        self.assertNotIn("example.test", self.delivery[1][1])

    def test_earlier_prediction_realerts_only_after_three_hours_and_daily_cap(self):
        accounts = forecast.accounts_from(self.state, self.roster)["Claude"]
        receipts = {"sent": []}
        self.assertEqual("sent", forecast.send_alerts("Claude", (NOW + 10 * forecast.HOUR, NOW + 20 * forecast.HOUR), accounts, NOW, receipts))
        self.assertEqual("deduped", forecast.send_alerts("Claude", (NOW + 8 * forecast.HOUR, NOW + 20 * forecast.HOUR), accounts, NOW, receipts))
        self.assertEqual("sent", forecast.send_alerts("Claude", (NOW + 6 * forecast.HOUR, NOW + 20 * forecast.HOUR), accounts, NOW, receipts))
        self.assertEqual("deduped", forecast.send_alerts("Claude", (NOW + forecast.HOUR, NOW + 20 * forecast.HOUR), accounts, NOW, receipts))
        self.assertEqual(4, len(self.delivery))

    def test_failed_delivery_still_records_history_for_next_hour(self):
        self.seed_history(5)
        with patch.object(forecast, "send_alerts", side_effect=OSError("delivery offline")):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(1, forecast.main([]))
        rows = [json.loads(line) for line in forecast.HISTORY.read_text().splitlines()]
        self.assertEqual(3, len(rows))
        self.assertEqual(NOW, rows[-1]["timestamp"])


if __name__ == "__main__":
    unittest.main()
