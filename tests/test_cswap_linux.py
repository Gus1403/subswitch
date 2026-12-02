#!/usr/bin/env python3
"""Focused safety coverage for the Linux Claude pointer compatibility CLI."""
import fcntl
import hashlib
import importlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import tests.network_guard_bootstrap  # noqa: F401,E402

REPO = Path(__file__).resolve().parents[1]
CSWAP = REPO / "bin" / "cswap"


class CswapLinuxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="subswitch-cswap-")
        root = Path(self.temp.name)
        self.config = root / "config" / "subswitch"; self.config.mkdir(parents=True)
        self.homes = [root / "claude-one", root / "claude-two"]
        for index, home in enumerate(self.homes, 1):
            home.mkdir()
            os.chmod(home, 0o700)
            (home / ".credentials.json").write_text(json.dumps({
                "email": "account%d@example.test" % index, "organizationUuid": "org-%d" % index,
                "claudeAiOauth": {"accessToken": "CANARY-TOKEN-%d" % index, "refreshToken": "DO-NOT-TOUCH-%d" % index},
            }))
            os.chmod(home / ".credentials.json", 0o600)
        (self.config / "config.json").write_text(json.dumps({"claude": {"homes": [str(home) for home in self.homes]}}))
        os.chmod(self.config / "config.json", 0o600)
        self.calls_path = root / "provider-calls.log"
        self.status_path = root / "provider-status"
        self.calls_path.write_text("")
        self.status_path.write_text("200")
        fixture_path = str(REPO / "tests" / "offline-provider")
        python_path = os.pathsep.join(
            value for value in (fixture_path, os.environ.get("PYTHONPATH", "")) if value
        )
        base = "https://offline-provider.test"
        self.env = dict(os.environ, SUBSWITCH_CONFIG_HOME=str(self.config),
                        SUBSWITCH_CLAUDE_USAGE_URL=base + "/usage",
                        SUBSWITCH_CLAUDE_PROFILE_URL=base + "/profile",
                        SUBSWITCH_TEST_PROVIDER_CALLS=str(self.calls_path),
                        SUBSWITCH_TEST_PROVIDER_STATUS=str(self.status_path),
                        SUBSWITCH_TEST_PROVIDER_NOW=str(time.time()),
                        PYTHONPATH=python_path)
        # Roster rendering now requires token-bound provider identity proof.
        # Seed that independent prerequisite; list still exercises direct usage.
        proof_at = time.time() - 60
        profiles = {}
        for index in (1, 2):
            email, org = "account%d@example.test" % index, "org-%d" % index
            profiles[str(index)] = {
                "email": email, "organizationUuid": org,
                "digest": hashlib.sha256((org + "\0" + email).encode()).hexdigest(),
                "accessTokenDigest": hashlib.sha256(("CANARY-TOKEN-%d" % index).encode()).hexdigest(),
                "at": proof_at,
            }
        (self.config / "state.json").write_text(json.dumps({"claudeVerifiedProfiles": profiles}))
        self.write_pointer(self.homes[0])

    def tearDown(self):
        self.temp.cleanup()

    def provider_calls(self, endpoint=None):
        calls = self.calls_path.read_text().splitlines()
        return calls.count(endpoint) if endpoint else len(calls)

    def reset_provider_calls(self):
        self.calls_path.write_text("")

    def set_usage_status(self, status):
        self.status_path.write_text(str(status))

    def write_pointer(self, home):
        pointer = self.config / "claude-current"; pointer.write_text(str(home) + "\n"); os.chmod(pointer, 0o600)

    def run_cswap(self, *args, check=True):
        result = subprocess.run([str(CSWAP), *args], env=self.env, text=True, capture_output=True)
        if check and result.returncode:
            self.fail("cswap failed: %s" % result.stderr)
        return result

    def run_ctl(self, *args, check=True, env=None):
        command_env = dict(self.env if env is None else env)
        result = subprocess.run(
            [str(REPO / "bin" / "subswitchctl"), *args],
            env=command_env, text=True, capture_output=True,
        )
        if check and result.returncode:
            self.fail("subswitchctl failed: %s" % result.stderr)
        return result

    def credential_state(self):
        return [(path.stat().st_ino, stat.S_IMODE(path.stat().st_mode), hashlib.sha256(path.read_bytes()).hexdigest())
                for path in [home / ".credentials.json" for home in self.homes]]

    def release_slot_budget(self, slot):
        state_path = self.config / "state.json"
        state = json.loads(state_path.read_text())
        entry = state["probeLedger"]["claude"][str(slot)]
        for field in (
            "direct_until_wall", "direct_boot_id", "direct_mono_at_write",
            "direct_original_duration", "last_direct_probe_at",
        ):
            entry.pop(field, None)
        state_path.write_text(json.dumps(state)); os.chmod(state_path, 0o600)

    def remove_embedded_identity(self, slot):
        credential = self.homes[slot - 1] / ".credentials.json"
        payload = json.loads(credential.read_text())
        payload.pop("email", None); payload.pop("organizationUuid", None)
        credential.write_text(json.dumps(payload)); os.chmod(credential, 0o600)

    def persist_identity(self, slot, email, organization):
        state_path = self.config / "state.json"
        state = json.loads(state_path.read_text())
        state.setdefault("claudeIdentities", {})[str(slot)] = {
            "email": email, "org": organization,
        }
        state_path.write_text(json.dumps(state)); os.chmod(state_path, 0o600)

    def test_list_and_status_render_daemon_compatible_json_without_token_leak(self):
        before = self.credential_state()
        payload = json.loads(self.run_cswap("list", "--json").stdout)
        self.assertEqual(1, payload["schemaVersion"]); self.assertEqual(1, payload["activeAccountNumber"])
        self.assertEqual(2, len(payload["accounts"]))
        first = payload["accounts"][0]
        self.assertTrue(first["active"]); self.assertEqual("ok", first["usageStatus"]); self.assertEqual(0, first["usageAgeSeconds"])
        self.assertEqual(12.5, first["usage"]["fiveHour"]["pct"]); self.assertEqual(34.0, first["usage"]["sevenDay"]["pct"])
        self.assertEqual("model-window", first["usage"]["scoped"][0]["name"])
        calls = self.provider_calls()
        roster = json.loads(self.run_cswap("roster", "--json").stdout)
        self.assertEqual(calls, self.provider_calls(), "roster must be cache-only")
        self.assertEqual(payload["activeAccountNumber"], roster["activeAccountNumber"])
        self.assertEqual(first["usage"], roster["accounts"][0]["usage"])
        self.assertEqual(payload, json.loads(self.run_cswap("status", "--json").stdout))
        self.assertEqual(before, self.credential_state())
        rendered = json.dumps(payload)
        self.assertNotIn("CANARY-TOKEN", rendered); self.assertNotIn("DO-NOT-TOUCH", rendered)
        cache = (self.config / "claude-usage-cache.json").read_text()
        self.assertNotIn("CANARY-TOKEN", cache); self.assertNotIn("DO-NOT-TOUCH", cache)
        state = json.loads((self.config / "state.json").read_text())
        ledger = state["probeLedger"]["claude"]["1"]
        self.assertEqual(
            hashlib.sha256(b"org-1|account1@example.test").hexdigest(),
            ledger["cache_identity"],
        )
        self.assertEqual("success", ledger["direct_reason"])
        self.assertIn("direct_observation_clock", ledger)

    def test_missing_inactive_credential_is_a_degraded_slot_not_a_roster_failure(self):
        """A missing inactive home must not make the daemon reuse a stale roster."""
        (self.config / "claude-usage-cache.json").write_text(json.dumps({
            str(self.homes[1]): {
                "email": "stale@example.test", "organizationUuid": "org-stale",
                "observedAt": time.time(), "usage": {"fiveHour": {"pct": 12.5}},
            },
        }))
        (self.homes[1] / ".credentials.json").unlink()

        roster = self.run_cswap("roster", "--json", check=False)

        self.assertEqual(0, roster.returncode, roster.stderr)
        cached = json.loads(roster.stdout)
        self.assertEqual(["unknown", "invalid-credential"], [
            account["usageStatus"] for account in cached["accounts"]
        ])
        self.assertFalse(cached["accounts"][1]["active"])
        for key in ("email", "organizationUuid", "usage"):
            self.assertNotIn(key, cached["accounts"][1], "absent credential cannot inherit cached evidence")
        self.assertEqual(0, self.provider_calls(), "roster must remain cache-only")

        listed = self.run_cswap("list", "--json", check=False)

        self.assertEqual(0, listed.returncode, listed.stderr)
        payload = json.loads(listed.stdout)
        self.assertEqual("ok", payload["accounts"][0]["usageStatus"])
        self.assertEqual("invalid-credential", payload["accounts"][1]["usageStatus"])
        self.assertEqual(1, self.provider_calls(), "only the viable slot may probe")

    def test_inactive_home_permissions_do_not_hide_healthy_accounts(self):
        self.homes[1].chmod(0o775)
        before = self.credential_state()
        roster = self.run_cswap("roster", "--json", check=False)
        self.assertEqual(0, roster.returncode, roster.stderr)
        accounts = json.loads(roster.stdout)["accounts"]
        self.assertEqual("invalid-credential", accounts[1]["usageStatus"])
        self.assertNotIn("email", accounts[1])
        self.assertEqual(0, self.provider_calls())
        listed = json.loads(self.run_cswap("list", "--json").stdout)
        self.assertEqual("ok", listed["accounts"][0]["usageStatus"])
        self.assertEqual("invalid-credential", listed["accounts"][1]["usageStatus"])
        self.assertNotEqual(0, self.run_cswap("switch", "2", check=False).returncode)
        self.assertEqual(before, self.credential_state())
        self.assertEqual(0o775, stat.S_IMODE(self.homes[1].stat().st_mode))

    def test_non_utf8_inactive_credential_does_not_abort_roster_or_list(self):
        (self.homes[1] / ".credentials.json").write_bytes(b"\xff\xfe")
        for command in ("roster", "list"):
            with self.subTest(command=command):
                result = self.run_cswap(command, "--json", check=False)
                self.assertEqual(0, result.returncode, result.stderr)
                payload = json.loads(result.stdout)
                self.assertEqual("invalid-credential", payload["accounts"][1]["usageStatus"])
                self.assertNotIn("email", payload["accounts"][1])
        self.assertEqual(1, self.provider_calls(), "only the viable list slot may probe")

    def test_switch_resolves_number_email_and_absolute_home_atomically(self):
        before = self.credential_state()
        payload = json.loads(self.run_cswap("switch", "2", "--json").stdout)
        pointer = self.config / "claude-current"
        self.assertEqual(str(self.homes[1]) + "\n", pointer.read_text())
        self.assertEqual(0o600, stat.S_IMODE(pointer.stat().st_mode)); self.assertEqual(2, payload["activeAccountNumber"])
        self.run_cswap("switch", "account1@example.test", "--json")
        self.assertEqual(str(self.homes[0]) + "\n", pointer.read_text())
        self.run_cswap("switch", str(self.homes[1]), "--json")
        self.assertEqual(str(self.homes[1]) + "\n", pointer.read_text())
        self.assertEqual(before, self.credential_state())

    def test_list_then_switch_uses_cached_identity_without_another_probe(self):
        self.remove_embedded_identity(2)
        self.run_cswap("list", "--json")
        self.assertEqual(3, self.provider_calls())
        before = self.provider_calls()

        payload = json.loads(self.run_cswap("switch", "2", "--json").stdout)

        self.assertEqual(2, payload["activeAccountNumber"])
        self.assertEqual(str(self.homes[1]) + "\n", (self.config / "claude-current").read_text())
        self.assertEqual(before, self.provider_calls(), "switch must not consume another probe episode")

    def test_profile_probe_persists_two_lane_binding_proof(self):
        """A cSwap profile success supplies both lanes' first daemon binding proof."""
        config_path = self.config / "config.json"
        config_path.write_text(json.dumps({"claude": {
            "homes": [str(home) for home in self.homes],
            "lanes": [str(home) for home in self.homes], "laneMode": "enforce",
        }}))
        os.chmod(config_path, 0o600)
        self.remove_embedded_identity(1)
        self.remove_embedded_identity(2)

        self.run_cswap("list", "--json")

        state = json.loads((self.config / "state.json").read_text())
        profiles = state["claudeLaneVerifiedProfiles"]
        self.assertEqual({"1", "2"}, set(profiles))
        for slot in ("1", "2"):
            self.assertEqual("profile@example.test", profiles[slot]["email"])
            self.assertEqual("profile-org", profiles[slot]["organizationUuid"])
            self.assertNotIn("CANARY-TOKEN", json.dumps(profiles[slot]))

    def test_switch_with_cached_identity_performs_zero_network_calls(self):
        self.remove_embedded_identity(2)
        self.run_cswap("list", "--json")
        self.reset_provider_calls()

        self.run_cswap("switch", "2", "--json")

        self.assertEqual(0, self.provider_calls())
        self.assertEqual(0, self.provider_calls("/profile"))
        self.assertEqual(0, self.provider_calls("/usage"))

    def test_denied_identity_probe_switches_with_persisted_stale_identity(self):
        self.remove_embedded_identity(2)
        self.run_cswap("list", "--json")
        cache_path = self.config / "claude-usage-cache.json"
        cache = json.loads(cache_path.read_text()); cache.pop(str(self.homes[1]))
        cache_path.write_text(json.dumps(cache)); os.chmod(cache_path, 0o600)
        self.persist_identity(2, "last-known@example.test", "last-known-org")
        before = self.provider_calls()

        result = self.run_cswap("switch", "2", "--json")

        self.assertEqual(before, self.provider_calls())
        self.assertIn("identity=stale", result.stderr)
        self.assertEqual(str(self.homes[1]) + "\n", (self.config / "claude-current").read_text())

    def test_rejects_bad_permissions_and_unallowlisted_target(self):
        os.chmod(self.homes[1] / ".credentials.json", 0o644)
        result = self.run_cswap("switch", "2", "--json", check=False)
        self.assertNotEqual(0, result.returncode); self.assertIn("mode 0600", result.stderr)
        os.chmod(self.homes[1] / ".credentials.json", 0o600)
        outside = Path(self.temp.name) / "outside"; outside.mkdir()
        (outside / ".credentials.json").write_text("{}"); os.chmod(outside / ".credentials.json", 0o600)
        result = self.run_cswap("switch", str(outside), "--json", check=False)
        self.assertNotEqual(0, result.returncode); self.assertIn("allowlist", result.stderr)

    def test_shared_ledger_paces_probes_and_429_freezes_every_kind_for_an_hour(self):
        self.run_cswap("list", "--json")
        self.assertEqual(2, self.provider_calls())
        self.run_cswap("status", "--json")
        self.assertEqual(2, self.provider_calls(), "daemon ledger must suppress another episode")
        cache_path = self.config / "claude-usage-cache.json"
        cache = json.loads(cache_path.read_text())
        cache[str(self.homes[0])]["observedAt"] -= 901
        cache_path.write_text(json.dumps(cache)); os.chmod(cache_path, 0o600)
        state_path = self.config / "state.json"
        self.release_slot_budget(1)
        self.set_usage_status(429)
        payload = json.loads(self.run_cswap("list", "--json").stdout)
        self.assertEqual("http-429", payload["accounts"][0]["usageStatus"])
        self.assertEqual(3, self.provider_calls())
        denied = self.run_ctl(
            "probe-admit", "--provider", "claude", "--slot", "1",
            "--kind", "identity", check=False,
        )
        self.assertEqual(75, denied.returncode)
        self.assertEqual("backoff", json.loads(denied.stdout)["reason"])
        state = json.loads(state_path.read_text())
        entry = state["probeLedger"]["claude"]["1"]
        self.assertGreaterEqual(entry["backoff_original_duration"], 3600)
        self.assertNotIn("backoffUntil", cache_path.read_text())

    def test_unmatched_daemon_reservation_is_due_again_for_cswap(self):
        admitted = self.run_ctl(
            "probe-admit", "--provider", "claude", "--slot", "1",
            "--kind", "usage",
        )
        self.assertEqual(True, json.loads(admitted.stdout)["admitted"])
        payload = json.loads(self.run_cswap("list", "--json").stdout)
        self.assertEqual(2, self.provider_calls(), "both slots need matching observations")
        self.assertEqual("ok", payload["accounts"][0]["usageStatus"])
        state = json.loads((self.config / "state.json").read_text())
        self.assertEqual("direct", state["probeLedger"]["claude"]["1"]["source"])

    def test_stale_last_good_never_reports_as_fresh_after_a_failed_probe(self):
        self.run_cswap("list", "--json")
        cache_path = self.config / "claude-usage-cache.json"
        cache = json.loads(cache_path.read_text())
        cache[str(self.homes[0])]["observedAt"] -= 901
        cache_path.write_text(json.dumps(cache)); os.chmod(cache_path, 0o600)
        self.release_slot_budget(1)
        self.set_usage_status(429)
        payload = json.loads(self.run_cswap("list", "--json").stdout)
        self.assertEqual("http-429", payload["accounts"][0]["usageStatus"])
        self.assertNotIn("usage", payload["accounts"][0])

    def test_roster_merges_direct_ledger_despite_peer_token_failure_and_recovers(self):
        """A failed slot must not strand direct observations from other slots."""
        # The subprocess fixture pins its clock at setUp; both observations
        # must precede that clock to remain valid local evidence.
        now = float(self.env["SUBSWITCH_TEST_PROVIDER_NOW"]) - 1
        state_path = self.config / "state.json"
        state = {
            "claudeVerifiedProfiles": {
                str(index): {
                    "email": "account%d@example.test" % index,
                    "organizationUuid": "org-%d" % index,
                    "digest": hashlib.sha256(("org-%d\0account%d@example.test" % (index, index)).encode()).hexdigest(),
                    "accessTokenDigest": hashlib.sha256(("CANARY-TOKEN-%d" % index).encode()).hexdigest(),
                    "at": now - 60,
                } for index in (1, 2)
            },
            "probeLedger": {"claude": {
                "1": {
                    "reason": "no-usable-token",
                    "direct_reason": "no-usable-token",
                },
                "2": {
                    "source": "direct",
                    "reason": "success",
                    "direct_reason": "success",
                    "observed_at": now,
                    "cache_identity": hashlib.sha256(b"org-2|account2@example.test").hexdigest(),
                    "windows": [
                        {"name": "fiveHour", "used_percent": 21.0,
                         "resets_at": now + 3600, "kind": "five_hour"},
                        {"name": "sevenDay", "used_percent": 31.0,
                         "resets_at": now + 86400, "kind": "weekly"},
                    ],
                },
            }},
        }
        state_path.write_text(json.dumps(state))
        os.chmod(state_path, 0o600)

        first = json.loads(self.run_cswap("roster", "--json").stdout)
        self.assertEqual("unknown", first["accounts"][0]["usageStatus"])
        self.assertEqual("ok", first["accounts"][1]["usageStatus"])
        self.assertEqual(21.0, first["accounts"][1]["usage"]["fiveHour"]["pct"])
        self.assertEqual(0, self.provider_calls())
        cache = json.loads((self.config / "claude-usage-cache.json").read_text())
        self.assertEqual(now, cache[str(self.homes[1])]["observedAt"])

        state["probeLedger"]["claude"]["1"] = {
            "source": "direct",
            "reason": "success",
            "direct_reason": "success",
            "observed_at": now + 1,
            "cache_identity": hashlib.sha256(b"org-1|account1@example.test").hexdigest(),
            "windows": [
                {"name": "fiveHour", "used_percent": 11.0,
                 "resets_at": now + 3600, "kind": "five_hour"},
                {"name": "sevenDay", "used_percent": 41.0,
                 "resets_at": now + 86400, "kind": "weekly"},
            ],
        }
        state_path.write_text(json.dumps(state))
        os.chmod(state_path, 0o600)

        recovered = json.loads(self.run_cswap("roster", "--json").stdout)
        self.assertEqual("ok", recovered["accounts"][0]["usageStatus"])
        self.assertEqual(11.0, recovered["accounts"][0]["usage"]["fiveHour"]["pct"])
        self.assertEqual(0, self.provider_calls())


class CswapRosterCacheTests(unittest.TestCase):
    def test_roster_reads_cached_usage_without_provider_access(self):
        with tempfile.TemporaryDirectory(prefix="subswitch-roster-") as directory:
            root = Path(directory)
            config = root / "config"
            home = root / "claude-one"
            config.mkdir()
            home.mkdir()
            os.chmod(config, 0o700)
            os.chmod(home, 0o700)
            credential = home / ".credentials.json"
            credential.write_text(json.dumps({
                "email": "account@example.test",
                "organizationUuid": "org-one",
                "claudeAiOauth": {"accessToken": "CANARY-TOKEN"},
            }))
            os.chmod(credential, 0o600)
            (config / "config.json").write_text(json.dumps({
                "claude": {"homes": [str(home)]},
            }))
            pointer = config / "claude-current"
            pointer.write_text(str(home) + "\n")
            os.chmod(pointer, 0o600)
            cache = config / "claude-usage-cache.json"
            cache.write_text(json.dumps({str(home): {
                "observedAt": time.time(),
                "email": "account@example.test", "organizationUuid": "org-one",
                "usage": {"fiveHour": {"pct": 12.5}},
            }}))
            os.chmod(cache, 0o600)
            (config / "state.json").write_text(json.dumps({"claudeVerifiedProfiles": {"1": {
                "email": "account@example.test", "organizationUuid": "org-one",
                "digest": hashlib.sha256(b"org-one\0account@example.test").hexdigest(),
                "accessTokenDigest": hashlib.sha256(b"CANARY-TOKEN").hexdigest(),
                "at": time.time() - 60,
            }}}))
            result = subprocess.run(
                [str(CSWAP), "roster", "--json"],
                env=dict(
                    os.environ,
                    SUBSWITCH_CONFIG_HOME=str(config),
                    SUBSWITCH_NETWORK_GUARD="1",
                    SUBSWITCH_CLAUDE_USAGE_URL="http://127.0.0.1:1/forbidden",
                ),
                text=True,
                capture_output=True,
                check=False,
            )
        self.assertEqual(0, result.returncode, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(1, payload["activeAccountNumber"])
        self.assertEqual("ok", payload["accounts"][0]["usageStatus"])
        self.assertEqual(12.5, payload["accounts"][0]["usage"]["fiveHour"]["pct"])
        self.assertTrue(payload["launchRouting"]["readOnly"])
        self.assertEqual("lane-dispatch-disabled", payload["accounts"][0]["launchEligibility"]["exclusionReason"])
        self.assertNotIn("CANARY-TOKEN", result.stdout)

    def test_roster_usage_age_is_elapsed_from_local_observed_at(self):
        with tempfile.TemporaryDirectory(prefix="subswitch-roster-age-") as directory:
            root = Path(directory)
            config = root / "config"
            home = root / "claude-one"
            config.mkdir()
            home.mkdir()
            os.chmod(config, 0o700)
            os.chmod(home, 0o700)
            credential = home / ".credentials.json"
            credential.write_text(json.dumps({
                "email": "account@example.test",
                "organizationUuid": "org-one",
                "claudeAiOauth": {"accessToken": "CANARY-TOKEN"},
            }))
            os.chmod(credential, 0o600)
            (config / "config.json").write_text(json.dumps({
                "claude": {"homes": [str(home)]},
            }))
            pointer = config / "claude-current"
            pointer.write_text(str(home) + "\n")
            os.chmod(pointer, 0o600)
            observed_at = time.time() - 900.5
            cache = config / "claude-usage-cache.json"
            cache.write_text(json.dumps({str(home): {
                "observedAt": observed_at,
                "email": "account@example.test", "organizationUuid": "org-one",
                "usage": {
                    "fiveHour": {"pct": 12.5},
                    "providerObservedAt": 1,
                },
            }}))
            os.chmod(cache, 0o600)
            (config / "state.json").write_text(json.dumps({"claudeVerifiedProfiles": {"1": {
                "email": "account@example.test", "organizationUuid": "org-one",
                "digest": hashlib.sha256(b"org-one\0account@example.test").hexdigest(),
                "accessTokenDigest": hashlib.sha256(b"CANARY-TOKEN").hexdigest(),
                "at": observed_at - 60,
            }}}))

            result = subprocess.run(
                [str(CSWAP), "roster", "--json"],
                env=dict(
                    os.environ,
                    SUBSWITCH_CONFIG_HOME=str(config),
                    SUBSWITCH_NETWORK_GUARD="1",
                    SUBSWITCH_CLAUDE_USAGE_URL="http://127.0.0.1:1/forbidden",
                ),
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(0, result.returncode, result.stderr)
        age = json.loads(result.stdout)["accounts"][0]["usageAgeSeconds"]
        self.assertGreater(age, 900.0)
        self.assertLess(age, 902.0)


class CswapLockedTickSwitchTests(CswapLinuxTests):
    """The locked tick's `cswap switch` child must never take control.lock.

    `execute_switch` runs inside the tick's own lock. Before `--no-probe` the
    child re-rendered its JSON through the probing path, which calls
    `subswitchctl probe-admit`/`probe-record`; an admitted probe then blocked
    forever on the lock its own parent held. The daemon now says explicitly
    that this invocation is the locked-tick one.
    """

    BOUND_SECONDS = 30.0

    def _recorder(self):
        recorder = Path(self.temp.name) / "subswitchctl-recorder"
        record = Path(self.temp.name) / "subswitchctl-calls.log"
        record.write_text("")
        recorder.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "open(%r, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
            "raise SystemExit(1)\n" % str(record)
        )
        os.chmod(recorder, 0o700)
        return recorder, record

    def _daemon(self):
        daemon_dir = str(REPO / "daemon")
        if daemon_dir not in sys.path:
            sys.path.insert(0, daemon_dir)
        environment = patch.dict(
            os.environ, {"SUBSWITCH_CONFIG_HOME": str(self.config)}
        )
        environment.start()
        self.addCleanup(environment.stop)
        previous_daemon = sys.modules.get("subswitchd")

        def restore_daemon_module():
            if previous_daemon is None:
                sys.modules.pop("subswitchd", None)
            else:
                sys.modules["subswitchd"] = previous_daemon

        self.addCleanup(restore_daemon_module)
        sys.modules.pop("subswitchd", None)
        return importlib.import_module("subswitchd")

    def test_tick_switch_renders_cached_json_without_the_control_client(self):
        recorder, record = self._recorder()
        self.env["SUBSWITCHCTL"] = str(recorder)
        self.reset_provider_calls()

        result = self.run_cswap("switch", "2", "--json", "--no-probe")

        payload = json.loads(result.stdout)
        self.assertEqual(2, payload["activeAccountNumber"])
        self.assertEqual(
            str(self.homes[1]),
            (self.config / "claude-current").read_text().strip(),
        )
        self.assertEqual("", record.read_text())
        self.assertEqual(0, self.provider_calls())

    def test_execute_switch_under_the_held_tick_lock_completes(self):
        daemon = self._daemon()
        calls = []

        def spy(arguments, **_kwargs):
            calls.append(list(arguments))
            return 0, json.dumps({"activeAccountNumber": 2}), ""

        decision = SimpleNamespace(
            provider="claude", to_account_id="2", reason="test",
        )
        state = daemon.default_state()
        handle = daemon.acquire_control_lock()
        try:
            with patch.object(daemon, "run_command", side_effect=spy), \
                    patch.object(
                        daemon, "_run_claude_roster",
                        return_value=(
                            0, json.dumps({"activeAccountNumber": 2}), "",
                        ),
                    ):
                switched = daemon.execute_switch(
                    decision, True, daemon.Log(Path(self.temp.name) / "d.log"),
                    state, 1000.0, {}, control_lock=handle,
                )
        finally:
            daemon.release_control_lock(handle)

        self.assertTrue(switched)
        self.assertEqual(
            [["cswap", "switch", "2", "--json", "--no-probe"]], calls,
        )

    def _with_lock_held(self, *arguments):
        lock = self.config / "control.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        handle = lock.open("a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            started = time.monotonic()
            result = subprocess.run(
                [str(REPO / "bin" / "subswitchctl"), *arguments],
                env=self.env, text=True, capture_output=True,
                timeout=self.BOUND_SECONDS,
            )
            return result, time.monotonic() - started
        finally:
            handle.close()

    def test_probe_record_with_the_lock_held_reports_busy_within_the_bound(self):
        result, elapsed = self._with_lock_held(
            "probe-record", "--provider", "claude", "--slot", "1",
            "--kind", "usage", "--status", "ok",
        )

        self.assertEqual(75, result.returncode, result.stderr)
        self.assertEqual({"status": "busy"}, json.loads(result.stdout))
        self.assertLess(elapsed, self.BOUND_SECONDS)

    def test_probe_admit_with_the_lock_held_denies_as_busy(self):
        result, elapsed = self._with_lock_held(
            "probe-admit", "--provider", "claude", "--slot", "1",
            "--kind", "usage",
        )

        self.assertEqual(75, result.returncode, result.stderr)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["admitted"])
        self.assertEqual("busy", payload["reason"])
        self.assertLess(elapsed, self.BOUND_SECONDS)


class CswapNetworkGuardTests(unittest.TestCase):
    def test_network_guard_rejects_pointer_http_without_probe_admit(self):
        script = """
import importlib.util, os
from pathlib import Path
p = Path(os.environ['CLAUDE_POINTER'])
s = importlib.util.spec_from_file_location('guarded_pointer', p)
m = importlib.util.module_from_spec(s); s.loader.exec_module(m)
try:
    m._request_json('http://127.0.0.1:1/bypass', 'token')
except Exception as exc:
    print(type(exc).__name__ + ':' + str(exc))
else:
    raise SystemExit('unguarded request unexpectedly allowed')
"""
        env = dict(os.environ, SUBSWITCH_NETWORK_GUARD="1",
                   CLAUDE_POINTER=str(REPO / "bin" / "claude_pointer.py"))
        result = subprocess.run(
            [os.environ.get("PYTHON", "python3"), "-c", script], env=env,
            text=True, capture_output=True,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("ProviderNetworkBypass", result.stdout)


if __name__ == "__main__":
    unittest.main()
