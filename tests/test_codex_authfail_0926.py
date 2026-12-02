"""`codex-rotate --reason auth`: a consumer-seen responses-API 401 excludes its
Codex home for a fixed TTL, without a usage latch, and is reported at most once
per home per hour. The local subscription claim alone never excludes a home.
Fixtures never touch the network or the live coordinator feed."""

import base64
import contextlib
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from tests import test_subswitchd_unit as unit
from tests.test_subswitchd_unit import REPO_ROOT, SubswitchdTestCase


PAST_CLAIM = "2026-09-19T04:56:35+00:00"


def _id_token(email, account_id, active_until=None):
    claims = {
        "email": email,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": account_id,
            "chatgpt_plan_type": "pro",
            "chatgpt_subscription_active_until": active_until,
        },
    }
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "x.%s.x" % body


class AuthFailureFixtures:
    # Borrow the Codex control fixtures without collecting their test class.
    write_fixture = unit.CodexControlTests.write_fixture
    run_main = unit.CodexControlTests.run_main

    def home(self, name, account_id, active_until=None):
        home = (Path(self.tempdir.name) / name).resolve()
        home.mkdir(mode=0o700)
        auth = home / "auth.json"
        auth.write_text(json.dumps({"tokens": {
            "account_id": account_id,
            "access_token": "token",
            "id_token": _id_token("%s@example.test" % name, account_id, active_until),
        }}), encoding="utf-8")
        os.chmod(auth, 0o600)
        return home

    def state(self):
        return self.d.merge_state(self.d.load_json(self.d.STATE_PATH, {}))

    def coord_lines(self):
        path = self.config_root / "coord.log"
        if not path.exists():
            return []
        return path.read_text(encoding="utf-8").splitlines()

    def pointer(self):
        return (self.config_root / "codex-current").read_text(encoding="utf-8").strip()

    def rotate_auth(self, home):
        return self.run_main(
            "codex-rotate", "--exhausted", str(home), "--reason", "auth"
        )

    def record_failure_on_disk(self, home, at):
        state = self.state()
        state["codexAuthFailures"][str(home)] = {"at": at, "count": 1}
        self.d.atomic_write(
            self.d.STATE_PATH, json.dumps(state, indent=2, sort_keys=True) + "\n"
        )


class CodexAuthFailureTests(AuthFailureFixtures, SubswitchdTestCase):
    # 1a/1c/1e: record, exclude everywhere a home is chosen, print the next home.
    def test_auth_rotate_records_excludes_and_prints_next_home(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first)
        before = time.time()

        code, stdout, stderr = self.rotate_auth(first)

        self.assertEqual((0, str(second) + "\n", ""), (code, stdout, stderr))
        self.assertEqual(str(second), self.pointer())
        record = self.state()["codexAuthFailures"][str(first)]
        self.assertEqual(1, record["count"])
        self.assertGreaterEqual(record["at"], before)
        self.assertEqual("codex-a@example.test", record["email"])
        self.assertAlmostEqual(
            record["at"] + self.d.CODEX_AUTH_FAILURE_TTL_SECONDS,
            record["excludedUntil"],
        )
        self.assertEqual(6 * 3600.0, self.d.CODEX_AUTH_FAILURE_TTL_SECONDS)
        self.assertEqual(
            {"admissible": False, "reason": "login-dead", "resetAt": None},
            json.loads(self.run_main("codex-home", "--check", str(first))[1]),
        )
        self.assertEqual((0, str(second) + "\n"), self.run_main("codex-home")[:2])
        # Rotating the healthy peer away (usage) must not hand the 401 home back.
        self.assertEqual(
            (3, '{"status":"fleet-exhausted","reason":"no-fresh-healthy-home"}\n'),
            self.run_main("codex-rotate", "--exhausted", str(second))[:2],
        )
        self.assertEqual(str(second), self.pointer())

    # 1b: a 401 is not a quota fact.
    def test_auth_rotate_writes_no_usage_latch(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        before = self.write_fixture([first, second], first)

        self.assertEqual(0, self.rotate_auth(first)[0])

        codex = self.state()["providers"]["codex"]
        self.assertNotIn(str(first), codex.get("exhausted") or {})
        self.assertNotIn(str(first), (codex.get("walled") or {}))
        self.assertEqual(
            before["providers"]["codex"].get("exhausted") or {},
            codex.get("exhausted") or {},
        )
        self.assertNotIn(
            str(first), (codex.get("auth_dead_accounts") or {}).get("codex", {})
        )

    def test_auth_rotate_with_no_peer_is_fleet_exhausted_and_still_records(self):
        only = self.home("codex-a", "acct-a")
        self.write_fixture([only], only)

        self.assertEqual(
            (3, '{"status":"fleet-exhausted","reason":"no-fresh-healthy-home"}\n'),
            self.rotate_auth(only)[:2],
        )
        self.assertIn(str(only), self.state()["codexAuthFailures"])
        self.assertEqual({}, self.state()["providers"]["codex"].get("exhausted") or {})

    def test_auth_rotate_from_stale_home_prints_current_pointer(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], second)

        self.assertEqual((0, str(second) + "\n"), self.rotate_auth(first)[:2])
        self.assertIn(str(first), self.state()["codexAuthFailures"])

    def test_codex_home_moves_pointer_off_auth_failed_home(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first)
        self.record_failure_on_disk(first, time.time())

        self.assertEqual((0, str(second) + "\n"), self.run_main("codex-home")[:2])
        self.assertEqual(str(second), self.pointer())

    # 1c: the TTL is fixed; afterwards the home is eligible again by itself.
    def test_ttl_expiry_makes_home_eligible_again(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], second)
        ttl = self.d.CODEX_AUTH_FAILURE_TTL_SECONDS
        now = time.time()

        self.record_failure_on_disk(first, now - ttl + 60.0)
        self.assertEqual(
            "login-dead",
            json.loads(self.run_main("codex-home", "--check", str(first))[1])["reason"],
        )
        self.record_failure_on_disk(first, now - ttl - 1.0)
        self.assertEqual(
            {"admissible": True, "reason": "ok", "resetAt": None},
            json.loads(self.run_main("codex-home", "--check", str(first))[1]),
        )
        self.assertEqual({}, self.d.codex_auth_failure_exclusions(
            self.state(), [str(first), str(second)], now,
        ))
        # The usage path can now choose it again.
        self.assertEqual(
            (0, str(first) + "\n"),
            self.run_main("codex-rotate", "--exhausted", str(second))[:2],
        )

    def test_repeat_within_ttl_counts_and_expired_record_restarts(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first)
        self.rotate_auth(first)
        self.rotate_auth(first)
        self.assertEqual(2, self.state()["codexAuthFailures"][str(first)]["count"])
        self.record_failure_on_disk(
            first, time.time() - self.d.CODEX_AUTH_FAILURE_TTL_SECONDS - 1.0
        )
        self.rotate_auth(first)
        self.assertEqual(1, self.state()["codexAuthFailures"][str(first)]["count"])

    # The claim alone never excludes (it lags renewals).
    def test_past_subscription_claim_alone_never_excludes(self):
        first = self.home("codex-a", "acct-a", active_until=PAST_CLAIM)
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first)

        self.assertEqual(
            PAST_CLAIM, self.d.codex_subscription_active_until(str(first))
        )
        self.assertEqual((0, str(first) + "\n"), self.run_main("codex-home")[:2])
        self.assertEqual(
            {"admissible": True, "reason": "ok", "resetAt": None},
            json.loads(self.run_main("codex-home", "--check", str(first))[1]),
        )
        self.assertEqual({}, self.d._codex_control_exclusions(
            {"homes": [str(first), str(second)]}, self.state(),
            [str(first), str(second)], time.time(),
        ))

    # --reason usage (and the default) keep the historical latch contract.
    def assert_usage_rotate_unchanged(self, *arguments):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first)

        code, stdout, _stderr = self.run_main(
            "codex-rotate", "--exhausted", str(first), *arguments
        )

        self.assertEqual((0, str(second) + "\n"), (code, stdout))
        state = self.state()
        self.assertEqual(
            "usage-limit",
            state["providers"]["codex"]["exhausted"][str(first)]["reason"],
        )
        self.assertEqual({}, state["codexAuthFailures"])
        self.assertEqual([], self.coord_lines())

    def test_reason_usage_default_is_unchanged(self):
        self.assert_usage_rotate_unchanged()

    def test_explicit_reason_usage_is_unchanged(self):
        self.assert_usage_rotate_unchanged("--reason", "usage")

    def test_unknown_reason_is_rejected(self):
        home = self.home("codex-a", "acct-a")
        self.write_fixture([home], home)
        with self.assertRaises(SystemExit):
            self.run_main("codex-rotate", "--exhausted", str(home), "--reason", "quota")

    # 1d: one coordinator line per home per hour, naming home and account.
    def test_one_coord_line_per_home_per_hour(self):
        first = self.home("codex-a", "acct-a", active_until=PAST_CLAIM)
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first)

        self.rotate_auth(first)
        self.rotate_auth(first)
        lines = self.coord_lines()
        self.assertEqual(1, len(lines), lines)
        line = lines[0]
        self.assertTrue(line.startswith("[COORD subswitch] codex %s (codex-a@example.test): "
                                        "401 al usar la cuenta; home excluido 6h; "
                                        "probable re-login de ese home" % first), line)
        self.assertIn("claim del token (puede estar atrasado): %s" % PAST_CLAIM, line)
        self.assertNotIn("vencida", line)
        self.assertNotIn("token", line.replace("claim del token", ""))
        # A different home has its own hourly budget.
        self.rotate_auth(second)
        self.assertEqual(2, len(self.coord_lines()))

        later = time.time() + self.d.CODEX_AUTH_COORD_INTERVAL_SECONDS + 1.0
        with patch.object(self.d.time, "time", return_value=later):
            self.rotate_auth(first)
        lines = self.coord_lines()
        self.assertEqual(3, len(lines), lines)
        self.assertIn("codex %s (" % first, lines[-1])
        log = (self.d.LOG_PATH).read_text(encoding="utf-8")
        self.assertIn("codex auth failure home=%s account=codex-a@example.test" % first, log)
        self.assertNotIn("x.ey", log)

    def test_coord_line_without_claim_omits_claim_clause(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first)

        self.rotate_auth(first)

        self.assertEqual(
            ["[COORD subswitch] codex %s (codex-a@example.test): 401 al usar la cuenta; "
             "home excluido 6h; probable re-login de ese home" % first],
            self.coord_lines(),
        )

    # 3: the record and the dedupe survive save/load, a stale daemon tick and
    # the delivery-state persistence, so the alert cannot repeat every minute.
    def test_dedupe_survives_save_load_tick_and_delivery_persist(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first)
        config = json.loads((self.config_root / "config.json").read_text())
        config.update({
            "enforce": False, "notify": False, "dailyProof": {"enabled": False},
            "alerts": {"rawClaudeProcesses": False},
        })
        config["codex"]["enabled"] = False
        stale_daemon_state = self.state()

        self.rotate_auth(first)
        self.assertEqual(1, len(self.coord_lines()))
        reloaded = self.d.merge_state(json.loads(self.d.STATE_PATH.read_text()))
        self.assertIn(str(first), reloaded["codexAuthFailures"])
        self.assertIn(str(first), reloaded["codexAuthCoordReported"])

        # The daemon tick loaded its state before the control write.
        self.d.tick(config, stale_daemon_state, False, self.log,
                    inventory_source=lambda: {})
        after_tick = self.state()
        self.assertIn(str(first), after_tick["codexAuthFailures"])
        self.assertIn(str(first), after_tick["codexAuthCoordReported"])
        self.assertIn(str(first), stale_daemon_state["codexAuthCoordReported"])

        stale_delivery_state = self.d.default_state()
        self.d._persist_delivery_state(stale_delivery_state)
        after_delivery = self.state()
        self.assertEqual(
            after_tick["codexAuthFailures"], after_delivery["codexAuthFailures"]
        )
        self.assertEqual(
            after_tick["codexAuthCoordReported"],
            after_delivery["codexAuthCoordReported"],
        )

        self.rotate_auth(first)
        self.assertEqual(1, len(self.coord_lines()))

    def test_status_json_exposes_auth_failure_records(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first)
        self.rotate_auth(first)

        code, stdout, _stderr = self.run_main("--status")

        self.assertEqual(0, code)
        status = json.loads(stdout)
        self.assertEqual(1, status["codexAuthFailures"][str(first)]["count"])
        self.assertIn(str(first), status["codexAuthCoordReported"])


class CodexAuthFailureTickTests(AuthFailureFixtures, SubswitchdTestCase):
    """The daemon tick never points at (or keeps) a 401-recorded home."""

    def run_tick(self, record=None, active=None):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        third = self.home("codex-c", "acct-c")
        homes = {"a": first, "b": second, "c": third}
        # A is walled; B is the most serviceable peer, C the next one.
        self.write_fixture(
            [first, second, third], homes[active or "a"],
            usages={str(first): 100.0, str(second): 5.0, str(third): 40.0}
            if active is None else {str(first): 10.0, str(second): 5.0, str(third): 40.0},
        )
        if record:
            self.record_failure_on_disk(homes[record], time.time())
        config = json.loads((self.config_root / "config.json").read_text())
        config.update({"dailyProof": {"enabled": False},
                       "alerts": {"rawClaudeProcesses": False}})
        daemon_state = self.state()
        snapshot = self.d._persisted_codex_snapshot(
            daemon_state, str(homes[active or "a"])
        )
        with contextlib.ExitStack() as stack:
            collect = stack.enter_context(patch.object(
                self.d, "collect_codex", return_value=snapshot,
            ))
            for name in ("scan_dead_codex_auth", "scan_unusable_codex_fleet",
                         "scan_unlanded_switches", "scan_walled_codex_processes"):
                stack.enter_context(patch.object(self.d, name))
            stack.enter_context(patch.object(self.d, "scan_codex_panes", return_value=[]))
            stack.enter_context(patch.object(
                self.d, "guard_codex_identities", return_value={},
            ))
            stack.enter_context(patch.object(
                self.d, "execute_codex_switch", return_value=False,
            ))
            summary = self.d.tick(config, daemon_state, True, self.log,
                                  inventory_source=lambda: {})
        switches = [
            decision for decision in summary["decisions"]
            if decision.get("provider") == "codex" and decision.get("kind") == "switch"
        ]
        return homes, collect, switches

    def test_control_without_record_tick_picks_most_serviceable_peer(self):
        homes, _collect, switches = self.run_tick()
        self.assertEqual([str(homes["b"])], [item["to_account_id"] for item in switches])

    def test_tick_does_not_point_at_auth_failed_home(self):
        homes, collect, switches = self.run_tick(record="b")
        self.assertEqual([str(homes["c"])], [item["to_account_id"] for item in switches])
        excluded = collect.call_args[0][4]
        self.assertTrue(excluded[str(homes["b"])].startswith("codex-auth-failure until "))

    def test_tick_moves_active_pointer_off_auth_failed_home(self):
        homes, _collect, switches = self.run_tick(record="a", active="a")
        self.assertEqual(
            [(str(homes["a"]), str(homes["b"]))],
            [(item["from_account_id"], item["to_account_id"]) for item in switches],
        )
        self.assertIn("codex-auth-failure", switches[0]["reason"])


class CodexAuthFailureDoctorTests(SubswitchdTestCase):
    def test_doctor_names_auth_failed_home_and_stale_claim(self):
        with tempfile.TemporaryDirectory() as fixture:
            root = Path(fixture)
            config_dir = root / ".config" / "subswitch"
            config_dir.mkdir(parents=True)
            now = time.time()
            state = {"codexIdentities": {}, "snapshots": {"codex": {"accounts": []}}}
            homes = []
            for slot, claim in ((1, None), (2, PAST_CLAIM), (3, None)):
                path = root / (".codex" if slot == 1 else ".codex-%d" % slot)
                path.mkdir(mode=0o700)
                email = "codex%d@example.test" % slot
                auth = path / "auth.json"
                auth.write_text(json.dumps({"tokens": {
                    "id_token": _id_token(email, "account-%d" % slot, claim),
                    "access_token": "codex-token-%d" % slot,
                    "account_id": "account-%d" % slot,
                }}))
                os.chmod(auth, 0o600)
                real = os.path.realpath(path)
                homes.append(real)
                state["codexIdentities"][real] = {"email": email}
                state["snapshots"]["codex"]["accounts"].append({
                    "account_id": real, "observed_at": now, "probe_succeeded_at": now,
                    "probe_allowed": True, "windows": [{
                        "name": "weekly", "used_percent": 10.0, "kind": "weekly",
                        "resets_at": now + 3600,
                    }],
                })
            failed_at = now - 600.0
            state["codexAuthFailures"] = {
                homes[0]: {"at": failed_at, "count": 1},
                # An expired record is history, not an exclusion.
                homes[2]: {"at": now - 7 * 3600.0, "count": 1},
            }
            (config_dir / "state.json").write_text(json.dumps(state))
            (config_dir / "config.json").write_text(json.dumps({
                "codex": {"homeGlob": str(root / ".codex*")},
            }))
            env = dict(os.environ, HOME=str(root), SUBSWITCH_CONFIG_HOME=str(config_dir))
            result = subprocess.run(
                ["bash", str(REPO_ROOT / "bin" / "doctor.sh"), "--quick"],
                env=env, text=True, capture_output=True, timeout=60,
            )
            report = json.loads(subprocess.run(
                ["bash", str(REPO_ROOT / "bin" / "doctor.sh"), "--quick", "--json"],
                env=env, text=True, capture_output=True, timeout=60,
            ).stdout)

        stamp = lambda epoch: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))
        lines = result.stdout.splitlines()
        self.assertIn("codex: 2/3 accounts healthy", lines, result.stdout)
        self.assertIn(
            "codex unhealthy: %s (codex1@example.test): auth 401 at %s, excluded until %s"
            % (homes[0], stamp(failed_at), stamp(failed_at + 6 * 3600.0)),
            lines, result.stdout,
        )
        self.assertIn(
            "INFO codex: %s (codex2@example.test): token claim active_until %s "
            "(stale claims are common; not acted on)" % (homes[1], PAST_CLAIM),
            lines, result.stdout,
        )
        self.assertFalse(any(homes[2] in line for line in lines), result.stdout)
        self.assertIn("FAIL: capability doctor", lines)
        rows = {row["home"]: row for row in report["codex"]}
        self.assertFalse(rows[homes[0]]["authHealthy"])
        # The claim is reported, never counted against health.
        self.assertTrue(rows[homes[1]]["authHealthy"])
        self.assertTrue(rows[homes[2]]["authHealthy"])
        self.assertIsNone(rows[homes[2]]["authFailure"])
