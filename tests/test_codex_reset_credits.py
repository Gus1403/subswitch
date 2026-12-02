"""Observable Linux Codex credit behavior with no provider transport."""

import os
import io
import json
import sys
import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))

import subswitchd as d  # noqa: E402
from codex_redeem import Candidate, Credit, choose  # noqa: E402
from policy import AccountSnapshot, ProviderSnapshot, Window, WindowKind  # noqa: E402


NOW = 1_800_000_000.0
HOMES = ("/fake/codex-1", "/fake/codex-2")
REAL_WRITE_CONTROL_STATE = d._write_control_state


def snapshot(percent=(100, 100), allowed=(False, False), reset=(NOW + 86400, NOW + 86400),
             observed_at=NOW):
    return ProviderSnapshot("codex", HOMES[0], tuple(
        AccountSnapshot(home, (Window("weekly", pct, WindowKind.WEEKLY, due),),
                        observed_at, credential_usable=True, probe_allowed=admitted,
                        probe_succeeded_at=observed_at)
        for home, pct, admitted, due in zip(HOMES, percent, allowed, reset)
    ))


class CreditTests(unittest.TestCase):
    def setUp(self):
        self.guard = patch.dict(os.environ, {"SUBSWITCH_NETWORK_GUARD": "1"})
        self.guard.start()
        self.addCleanup(self.guard.stop)
        self.state = d.default_state()
        self.state["codexRedeem"] = {"attempts": {}, "lastAt": {}, "starvationEpisode": None}
        self.state["codexIdentities"] = {
            home: {"accountId": "id" + str(index), "email": "e" + str(index)}
            for index, home in enumerate(HOMES)
        }
        d._CODEX_DIRECT_CREDITS.clear()
        d._CODEX_CREDIT_PROBES.clear()
        self.config = {"codex": {"homes": list(HOMES)}, "redeem": {}}
        self.log = unittest.mock.Mock()
        self.saved = []
        def fake_notify(message, key, state, now, log, **_):
            state.setdefault("notifications", {})[key] = now
            return True
        self.patches = [
            patch.object(d, "resolve_codex_homes", return_value=list(HOMES)),
            patch.object(d, "_write_control_state", side_effect=lambda state: self.saved.append(
                __import__("copy").deepcopy(state["codexRedeem"]))),
            patch.object(d, "_write_coord_line", return_value=True),
            patch.object(d, "notify", side_effect=fake_notify),
        ]
        for index, item in enumerate(self.patches):
            started = item.start()
            if index == 2:
                self.coord = started
            if index == 3:
                self.alert = started
            self.addCleanup(item.stop)
        self.credit(HOMES[0], "c1", NOW + 7200)

    def credit(self, home, cid, expiry):
        identity = self.state["codexIdentities"][home]
        d._CODEX_DIRECT_CREDITS[home] = (
            "%s|%s" % (identity["accountId"], identity["email"]),
            (Credit(cid, expiry, "codex_rate_limits"),),
        )

    def run_scan(self, snap=None, at=NOW):
        return d.scan_codex_reset_credits(
            self.config, self.state, snap or snapshot(), at, True, self.log)

    def test_separate_credit_inventory_parse_count_and_choice(self):
        usage = {"rate_limit": {"allowed": False, "primary_window": {
            "used_percent": 100, "limit_window_seconds": 604800,
            "reset_at": NOW + 86400,
        }}}
        payload = {"available_count": 1, "total_earned_count": 2,
                   "history_enabled": True, "credits": [
            {"id": "c1", "status": "available", "reset_type": "codex_rate_limits",
             "expires_at": "2027-01-16T08:00:00Z", "is_supported_by_plan": True},
            {"id": "spent", "status": "redeemed", "reset_type": "codex_rate_limits"},
        ]}
        parsed = d._parse_codex_reset_credits(payload)
        self.assertEqual(["c1"], [credit.id for credit in parsed])
        self.assertIsNotNone(parsed[0].expires_at)
        self.assertEqual((HOMES[0], parsed[0], "starvation"), choose([
            Candidate(HOMES[0], 100, NOW + 86400, False, NOW, parsed),
            Candidate(HOMES[1], 100, NOW + 86400, False, NOW, ()),
        ], NOW))
        auth = {"tokens": {"access_token": "fake", "account_id": "id0"}}
        with patch.object(d, "_codex_auth_snapshot", return_value=(auth, "fake-sha")), \
             patch.object(d, "provider_call", return_value=d.ProviderCallResult(
                 True, "success", json.dumps(usage).encode())), \
             patch.object(d.urllib.request, "urlopen") as network:
            windows, allowed = d._codex_direct_observation(
                HOMES[0], self.state, NOW, {}, self.log)
            network.assert_not_called()
        self.assertFalse(allowed)
        self.assertEqual(100, windows[0].used_percent)
        with patch.object(d, "_codex_auth_snapshot", return_value=(auth, "fake-sha")), \
             patch.object(d, "_codex_identity_from_auth", return_value=self.state["codexIdentities"][HOMES[0]]), \
             patch.object(d, "provider_call", return_value=d.ProviderCallResult(
                 True, "success", json.dumps(payload).encode())):
            d._refresh_codex_reset_credits(self.config, self.state, HOMES[0], NOW,
                                           self.log, force=True)
        self.assertEqual(1, self.state["codexResetCredits"][HOMES[0]]["availableCount"])
        self.assertEqual("ok", self.state["codexResetCredits"][HOMES[0]]["status"])
        self.assertEqual("c1", d._redeem_candidates(
            self.config, self.state, snapshot(), NOW)[0].credits[0].id)

    def test_credit_get_uses_separate_endpoint_and_home_cache(self):
        payload = {"credits": [{"id": "c1", "status": "available",
                    "reset_type": "codex_rate_limits", "expires_at": "2027-01-16T08:00:00Z"}]}
        auth = {"tokens": {"access_token": "fake", "account_id": "id0"}}
        requests = []
        def call(_state, _key, kind, _now, _config, _log, operation, **_options):
            self.assertEqual("credits", kind)
            with d._provider_gate_context():
                return d.ProviderCallResult(True, "success", operation())
        def urlopen(request, timeout):
            self.assertEqual(10, timeout)
            self.assertEqual({"Authorization", "Chatgpt-account-id", "User-agent"},
                             set(request.headers))
            requests.append((request.full_url, request.get_method()))
            return io.BytesIO(json.dumps(payload).encode())
        with patch.object(d, "_codex_auth_snapshot", return_value=(auth, "fake-sha")), \
             patch.object(d, "_codex_identity_from_auth", return_value=self.state["codexIdentities"][HOMES[0]]), \
             patch.object(d, "provider_call", side_effect=call), \
             patch.object(d.urllib.request, "urlopen", side_effect=urlopen):
            for at in (NOW, NOW + 60, NOW + 1800):
                d._refresh_codex_reset_credits(self.config, self.state, HOMES[0], at, self.log)
        self.assertEqual([(d.CODEX_RESET_CREDITS_URL, "GET")] * 2, requests)

    def _read_then_denied(self, reason, second_identity=None):
        payload = {"credits": [{"id": "c1", "status": "available",
                    "reset_type": "codex_rate_limits", "expires_at": "2027-01-16T08:00:00Z"}]}
        auth = {"tokens": {"access_token": "fake", "account_id": "id0"}}
        first = self.state["codexIdentities"][HOMES[0]]
        good = d.ProviderCallResult(True, "success", json.dumps(payload).encode())
        identities = [first, second_identity or first, second_identity or first]
        with patch.object(d, "_codex_auth_snapshot", return_value=(auth, "fake-sha")), \
             patch.object(d, "_codex_identity_from_auth", side_effect=identities), \
             patch.object(d, "provider_call", side_effect=[
                 good, d.ProviderCallResult(False, reason), good]) as call:
            rows = []
            for at in (NOW, NOW + 1800, NOW + 1860):
                d._refresh_codex_reset_credits(self.config, self.state, HOMES[0], at, self.log)
                rows.append(dict(self.state["codexResetCredits"][HOMES[0]]))
        return rows, call.call_count

    def test_scheduler_held_read_keeps_the_last_answer_and_asks_next_tick(self):
        # 2026-11-30: gus@ was due at 23:38:00Z, the ledger held it until 23:38:07Z,
        # and a good count became "unknown" for the next thirty minutes.
        for reason in ("interval", "phase"):
            with self.subTest(reason):
                d._CODEX_DIRECT_CREDITS.clear()
                d._CODEX_CREDIT_PROBES.clear()
                rows, calls = self._read_then_denied(reason)
                self.assertEqual(rows[0], rows[1])
                self.assertEqual(("ok", 1), (rows[1]["status"], rows[1]["availableCount"]))
                self.assertEqual(3, calls)
                self.assertEqual(NOW + 1860, rows[2]["observedAt"])

    def test_backoff_or_another_identity_still_reads_unknown(self):
        for reason, identity in (("backoff", None),
                                 ("interval", {"accountId": "other", "email": "other"})):
            with self.subTest(reason):
                d._CODEX_DIRECT_CREDITS.clear()
                d._CODEX_CREDIT_PROBES.clear()
                rows, _ = self._read_then_denied(reason, identity)
                self.assertEqual("unknown", rows[1]["status"])
                self.assertIsNone(rows[1]["availableCount"])

    def test_unreachable_credit_inventory_is_unknown_without_stopping_scan(self):
        self.state.setdefault("codexResetCredits", {})[HOMES[0]] = {"availableCount": 1,
            "soonestExpiry": NOW + 3600, "observedAt": NOW - 1800}
        auth = {"tokens": {"access_token": "fake", "account_id": "id0"}}
        from urllib.error import URLError
        with patch.object(d, "_codex_auth_snapshot", return_value=(auth, "fake-sha")), \
             patch.object(d, "provider_call", side_effect=URLError("offline")):
            d._refresh_codex_reset_credits(self.config, self.state, HOMES[0], NOW,
                                           self.log, force=True)
        self.assertIsNone(self.state["codexResetCredits"][HOMES[0]]["availableCount"])
        self.assertEqual("unknown", self.state["codexResetCredits"][HOMES[0]]["status"])
        self.assertEqual((), d._redeem_candidates(
            self.config, self.state, snapshot(), NOW)[0].credits)
        self.assertIsNone(self.run_scan())

    def test_starvation_redeems_once_and_persists_key_before_post(self):
        self.credit(HOMES[1], "c2", NOW + 3600)
        calls = []
        def post(home, credit, key, state, *_):
            calls.append((home, credit.id, key))
            self.assertEqual(key, self.saved[-1]["attempts"][__import__("hashlib").sha256(
                credit.id.encode()).hexdigest()[:12]]["requestId"])
            return {"code": "reset", "windows_reset": 1}
        with patch.object(d, "_redeem_post", side_effect=post), \
             patch.object(d, "_redeem_confirm", return_value=True):
            self.assertEqual("redeemed", self.run_scan())
            self.assertIsNone(self.run_scan())
        self.assertEqual([(HOMES[1], "c2")], [(h, c) for h, c, _ in calls])
        self.assertEqual(1, self.state["operationalCounters"]["codex_reset_credits_redeemed"])
        self.coord.assert_called_once()
        self.assertIn("codex reset credit redeemed on codex-2", self.coord.call_args.args[1])

    def test_starvation_spends_the_account_whose_own_reset_is_farthest(self):
        # Live 2026-11-22: every credit expired Dec 1 within minutes of each
        # other; ordering by expiry picked the account that would reset on
        # its own in 31 h and a credit restarts its 7-day window.
        soon = Credit("soon", NOW + 9 * 86400, "codex_rate_limits")
        later = Credit("later", NOW + 9 * 86400 + 1300, "codex_rate_limits")
        self.assertEqual((HOMES[1], later, "starvation"), choose([
            Candidate(HOMES[0], 100, NOW + 31 * 3600, False, NOW, (soon,)),
            Candidate(HOMES[1], 100, NOW + 6 * 86400, False, NOW, (later,)),
        ], NOW))

    def test_spare_quota_vetoes_starvation(self):
        with patch.object(d, "_redeem_post") as post:
            self.assertIsNone(self.run_scan(snapshot((100, 20), (False, True))))
            post.assert_not_called()

    def test_account_at_95_percent_spends_its_own_credit(self):
        # Spend an account's credit when it is 5% from its
        # weekly limit, even while another account still has room.
        far = NOW + 5 * 86400
        with patch.object(d, "_redeem_post", return_value={"code": "reset"}) as post, \
             patch.object(d, "_redeem_confirm", return_value=True):
            self.assertIsNone(self.run_scan(snapshot((94, 20), (True, True), (far, far))))
            post.assert_not_called()
            self.assertEqual("redeemed", self.run_scan(snapshot((95, 20), (True, True), (far, far))))
        self.assertEqual((HOMES[0], "c1"), (post.call_args.args[0], post.call_args.args[1].id))
        self.assertIn("reason=threshold", self.coord.call_args.args[1])

    def test_95_percent_rule_keeps_a_credit_when_the_account_resets_within_a_day(self):
        soon = Credit("soon", NOW + 9 * 86400, "codex_rate_limits")
        self.assertIsNone(choose([
            Candidate(HOMES[0], 100, NOW + 4 * 3600, False, NOW, (soon,)),
            Candidate(HOMES[1], 20, NOW + 5 * 86400, True, NOW, ()),
        ], NOW))
        self.assertEqual((HOMES[0], soon, "threshold"), choose([
            Candidate(HOMES[0], 100, NOW + 6 * 86400, False, NOW, (soon,)),
            Candidate(HOMES[1], 20, NOW + 5 * 86400, True, NOW, ()),
        ], NOW))

    def test_95_percent_rule_uses_the_soonest_expiring_credit_and_never_stale_usage(self):
        first = Credit("first", NOW + 3 * 86400, "codex_rate_limits")
        last = Credit("last", NOW + 9 * 86400, "codex_rate_limits")
        row = lambda seen: Candidate(HOMES[0], 96, NOW + 5 * 86400, True, seen, (last, first))
        self.assertEqual((HOMES[0], first, "threshold"), choose([row(NOW)], NOW))
        self.assertIsNone(choose([row(NOW - 3600)], NOW))

    def test_expiry_harvest_threshold_and_last_hour(self):
        self.credit(HOMES[0], "near", NOW + 1800)
        with patch.object(d, "_redeem_post", return_value={"code": "already_redeemed"}) as post, \
             patch.object(d, "_redeem_confirm", return_value=True):
            self.assertIsNone(self.run_scan(snapshot((14, 20), (True, True))))
            self.assertEqual("redeemed", self.run_scan(snapshot((15, 20), (True, True))))
            post.assert_called_once()

    def test_expiry_notice_at_24_hours_without_early_redeem(self):
        self.credit(HOMES[0], "soon", NOW + 20 * 3600)
        with patch.object(d, "_redeem_post") as post:
            self.assertIsNone(self.run_scan(snapshot((20, 20), (True, True))))
            self.assertIsNone(self.run_scan(snapshot((20, 20), (True, True))))
            post.assert_not_called()
        self.alert.assert_called_once()
        self.assertIn("expires at", self.alert.call_args.args[0])

    def test_cooldown_and_failed_responses(self):
        self.config["redeem"]["cooldownSeconds"] = 600
        self.state["codexRedeem"]["lastAt"][HOMES[0]] = NOW - 60
        with patch.object(d, "_redeem_post", return_value={"code": "nothing_to_reset"}) as post:
            self.assertIsNone(self.run_scan())
            post.assert_not_called()
            self.assertEqual("nothing_to_reset", self.run_scan(at=NOW + 600))
        self.assertEqual(1, self.state["operationalCounters"]["codex_reset_credit_failures"])
        self.coord.assert_called_once()
        self.assertIn("attempt failed on codex-1", self.coord.call_args.args[1])

    def test_http_failures_are_recorded_without_second_attempt(self):
        for code in (400, 500):
            with self.subTest(code=code):
                self.state["codexRedeem"] = {"attempts": {}, "lastAt": {}, "starvationEpisode": None}
                from urllib.error import HTTPError
                with patch.object(d, "_redeem_post", side_effect=HTTPError("https://fake", code, "x", {}, None)) as post:
                    self.assertEqual("ambiguous" if code == 500 else "http-400", self.run_scan())
                    self.assertIsNone(self.run_scan())
                    post.assert_called_once()

    def test_ambiguous_http_retries_same_key_after_cooldown(self):
        from urllib.error import HTTPError
        with patch.object(d, "_redeem_post", side_effect=[
            HTTPError("https://fake", 500, "x", {}, None), {"code": "reset"},
        ]) as post, patch.object(d, "_redeem_confirm", return_value=True):
            self.assertEqual("ambiguous", self.run_scan())
            self.assertIsNone(self.run_scan(at=NOW + 1200))
            self.assertEqual("redeemed", self.run_scan(
                snapshot(observed_at=NOW + 1800), at=NOW + 1800))
            self.assertEqual(2, post.call_count)
            self.assertEqual(post.call_args_list[0].args[2], post.call_args_list[1].args[2])

    def test_missing_usage_does_not_start_a_second_starvation_episode(self):
        with patch.object(d, "_redeem_post", return_value={"code": "nothing_to_reset"}) as post:
            self.assertEqual("nothing_to_reset", self.run_scan())
            first_episode = self.state["codexRedeem"]["starvationEpisode"]
            partial = ProviderSnapshot("codex", HOMES[0], snapshot().accounts[:1])
            self.assertIsNone(self.run_scan(partial, at=NOW + 60))
            self.assertEqual(first_episode, self.state["codexRedeem"]["starvationEpisode"])
            self.credit(HOMES[1], "c2", NOW + 3600)
            self.assertIsNone(self.run_scan(snapshot(observed_at=NOW + 1800), at=NOW + 1800))
            post.assert_called_once()

    def test_crash_after_reservation_does_not_repost(self):
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(d, "STATE_PATH", Path(folder) / "state.json"), \
             patch.object(d, "_write_control_state", REAL_WRITE_CONTROL_STATE), \
             patch.object(d, "_redeem_post", side_effect=[SystemExit("crash"), {"code": "reset"}]) as post, \
             patch.object(d, "_redeem_confirm", return_value=True):
            with self.assertRaises(SystemExit):
                self.run_scan()
            self.state = d.merge_state(d.load_json(d.STATE_PATH, {}))
            self.assertEqual("reserved", next(iter(self.state["codexRedeem"]["attempts"].values()))["status"])
            self.assertEqual("redeemed", self.run_scan())
            self.assertEqual(2, post.call_count)
            self.assertEqual(post.call_args_list[0].args[2], post.call_args_list[1].args[2])

    def test_mutex_refuses_concurrent_redemption(self):
        entered = threading.Event()
        release = threading.Event()
        def post(*_):
            entered.set()
            release.wait(2)
            return {"code": "reset"}
        with patch.object(d, "_redeem_post", side_effect=post) as mocked, \
             patch.object(d, "_redeem_confirm", return_value=True):
            worker = threading.Thread(target=self.run_scan)
            worker.start()
            self.assertTrue(entered.wait(2))
            self.assertIsNone(self.run_scan())
            release.set()
            worker.join(2)
            mocked.assert_called_once()

    def test_network_guard_refuses_real_consume_boundary(self):
        with patch.object(d.urllib.request, "urlopen") as network:
            with self.assertRaisesRegex(RuntimeError, "network guard"):
                d._redeem_post(HOMES[0], Credit("c1", NOW + 7200, "codex_rate_limits"),
                               "fake-request", self.state, NOW, self.config, self.log)
            network.assert_not_called()


if __name__ == "__main__":
    unittest.main()
