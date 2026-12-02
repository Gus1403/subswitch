"""Claude direct observations stay current while the roster stays fresh."""

import json
import hashlib
import importlib.util
import os
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import FakeSchedulerClock, Response, SubswitchdTestCase


FIXTURE = Path(__file__).parent / "fixtures" / "claude-usage-synthetic-weekly-20261105.json"


class ClaudeDueReadTests(SubswitchdTestCase):
    def setUp(self):
        super().setUp()
        self.names = ("one", "two", "three", "4")
        self.now = 10_000.0
        self.homes = []
        for slot in range(1, 5):
            home = Path(self.tempdir.name) / ("claude-%s" % slot)
            home.mkdir()
            os.chmod(home, 0o700)
            credential = home / ".credentials.json"
            credential.write_text(json.dumps({"claudeAiOauth": {"accessToken": "token-%s" % slot}}))
            credential.chmod(0o600)
            self.homes.append(home)
        self.config = {
            "host": {"role": "server"},
            "probing": {"directMinIntervalSeconds": 900},
            "claude": {"homes": [str(home) for home in self.homes],
                       "planGuard": False, "identityGuard": False},
        }
        self.roster = {"activeAccountNumber": 3, "accounts": [
            self.claude_payload(number=slot, active=slot == 3,
                                email="%s@example.test" % self.names[slot - 1],
                                organizationUuid="org-%s" % self.names[slot - 1],
                                accessTokenDigest=hashlib.sha256(
                                    ("token-%s" % slot).encode()
                                ).hexdigest())["accounts"][0]
            for slot in range(1, 5)
        ]}
        self.payload = json.loads(FIXTURE.read_text())["responses"][".claude"]

    def seed(self, state, slot, observed_at):
        name = self.names[slot - 1]
        identity = self.d._claude_usage_identity("org-%s" % name,
                                                "%s@example.test" % name)
        state["probeLedger"]["claude"][str(slot)] = {
            "source": "direct", "direct_reason": "success",
            "cache_identity": self.d._identity_digest(identity),
            "observed_at": observed_at,
            "last_usage_probe_at": observed_at,
            "windows": [{"name": "sevenDay", "kind": "weekly",
                         "used_percent": 20.0, "resets_at": 100_000.0}],
        }
        state.setdefault("claudeLaneVerifiedProfiles", {})[str(slot)] = {
            "digest": self.d.account_digest("org-%s" % name, "%s@example.test" % name),
            "organizationUuid": "org-%s" % name,
            "email": "%s@example.test" % name,
            "accessTokenDigest": hashlib.sha256(("token-%s" % slot).encode()).hexdigest(),
        }

    def run_tick(self, state, now):
        state["claudeTelemetry"] = {
            "at": now, "lastCollectionMode": "telemetry", "payload": self.roster,
        }
        clock = FakeSchedulerClock(now, now)
        mode, slots = self.d.claude_collection_mode(
            self.config, state, now, clock=clock,
        )
        with patch.object(self.d, "_claude_token_email",
                          side_effect=self.verified_claude_owner), patch.object(
            self.d.urllib.request, "urlopen", return_value=Response(self.payload)
        ) as request:
            snapshot = self.d.collect_claude(
                self.config["claude"], now, self.log, state,
                telemetry=mode == "telemetry", runtime_config=self.config,
                probe_slots=slots, clock=clock,
            )
        return mode, slots, request.call_count, snapshot

    def test_fresh_roster_reads_due_slot_but_respects_interval_backoff_and_missing_token(self):
        state = self.d.default_state()
        for slot in range(1, 5):
            self.seed(state, slot, self.now - 600)
        self.seed(state, 4, self.now - 1300)
        state["claudeTelemetry"] = {"at": self.now, "lastCollectionMode": "telemetry",
                                     "payload": self.roster}
        self.assertEqual(("direct", ("4",)), self.d.claude_collection_mode(
            self.config, state, self.now, clock=FakeSchedulerClock(self.now, self.now)
        ))
        mode, slots, requests, _ = self.run_tick(state, self.now)
        self.assertEqual(("direct", ("4",), 1), (mode, slots, requests))
        self.assertEqual(self.now, state["probeLedger"]["claude"]["4"]["observed_at"])
        self.assertNotIn("4", self.run_tick(state, self.now + 600)[1])

        blocked = self.d.default_state()
        for slot in range(1, 5):
            self.seed(blocked, slot, self.now - (1300 if slot == 4 else 600))
        self.d._set_deadline(blocked["probeLedger"]["claude"]["4"], "backoff", 3600,
                             self.d._clock_reading(FakeSchedulerClock(self.now, self.now)))
        self.d.STATE_PATH.write_text(json.dumps(blocked))
        self.assertEqual(("telemetry", (), 0), self.run_tick(blocked, self.now)[:3])
        self.assertGreater(blocked["probeCounters"]["scheduler_denials"]["claude"]["backoff"], 0)

        (self.homes[3] / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": ""}})
        )
        no_token = self.d.default_state()
        for slot in range(1, 5):
            self.seed(no_token, slot, self.now - (1300 if slot == 4 else 600))
        self.d.STATE_PATH.write_text(json.dumps(no_token))
        self.assertEqual(0, self.run_tick(no_token, self.now)[2])
        self.assertEqual(0, self.run_tick(no_token, self.now + 60)[2])

    def test_two_hours_of_fresh_rosters_keep_usable_slots_eligible(self):
        state = self.d.default_state()
        for slot in range(1, 5):
            self.seed(state, slot, self.now - 850)
        spec = importlib.util.spec_from_file_location(
            "claude_due_pointer", Path(__file__).parents[1] / "bin" / "claude_pointer.py",
        )
        pointer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pointer)
        reads = {str(slot): 0 for slot in range(1, 5)}
        for now in range(int(self.now), int(self.now) + 7201, 60):
            mode, slots, requests, _ = self.run_tick(state, float(now))
            self.assertLessEqual(requests, len(slots))
            for slot in slots:
                reads[slot] += 1
            for slot in reads:
                age = now - state["probeLedger"]["claude"][slot]["observed_at"]
                self.assertLess(age, 1200, (slot, now, mode, slots, age))
                explanation = {}
                pointer._launch_weight(
                    self.homes[int(slot) - 1], tuple(self.homes), state, float(now),
                    runtime_config=self.config, explanation=explanation,
                )
                self.assertTrue(explanation["eligible"], (slot, now, explanation))
        self.assertTrue(all(count >= 7 for count in reads.values()), reads)

    def test_due_order_is_oldest_first_and_budget_denial_is_counted(self):
        state = self.d.default_state()
        for slot, age in enumerate((1300, 1700, 1500, 1200), 1):
            self.seed(state, slot, self.now - age)
        state["claudeTelemetry"] = {"at": self.now, "lastCollectionMode": "telemetry",
                                     "payload": self.roster}
        clock = FakeSchedulerClock(self.now, self.now)
        self.assertEqual(("direct", ("2", "3", "1", "4")),
                         self.d.claude_collection_mode(self.config, state, self.now, clock=clock))
        self.d._set_deadline(state["probeLedger"]["claude"]["2"], "backoff", 3600,
                             self.d._clock_reading(clock))
        self.d.STATE_PATH.write_text(json.dumps(state))
        self.assertEqual(("direct", ("3", "1", "4")),
                         self.d.claude_collection_mode(self.config, state, self.now, clock=clock))
        self.assertGreater(state["probeCounters"]["scheduler_denials"]["claude"]["backoff"], 0)

    def test_near_wall_cache_requests_a_bounded_direct_read_after_ten_minutes(self):
        state = self.d.default_state()
        for slot in range(1, 5):
            self.seed(state, slot, self.now - 500)
        state["probeLedger"]["claude"]["3"]["observed_at"] = self.now - 650
        state["probeLedger"]["claude"]["3"]["last_usage_probe_at"] = self.now - 650
        state["probeLedger"]["claude"]["3"]["windows"][0]["used_percent"] = 96.0
        state["claudeTelemetry"] = {"at": self.now, "lastCollectionMode": "telemetry",
                                    "payload": self.roster}
        self.assertEqual(("direct", ("3",)), self.d.claude_collection_mode(
            self.config, state, self.now, clock=FakeSchedulerClock(self.now, self.now)))
        self.d._set_deadline(state["probeLedger"]["claude"]["3"], "backoff", 3600,
                             self.d._clock_reading(FakeSchedulerClock(self.now, self.now)))
        self.d.STATE_PATH.write_text(json.dumps(state))
        self.assertEqual(("telemetry", ()), self.d.claude_collection_mode(
            self.config, state, self.now, clock=FakeSchedulerClock(self.now, self.now)))

    def test_stale_near_wall_roster_requests_read_when_direct_cache_is_lower(self):
        state = self.d.default_state()
        for slot in range(1, 5):
            self.seed(state, slot, self.now - 500)
        self.roster["accounts"][2]["usage"]["sevenDay"]["pct"] = 96.0
        self.roster["accounts"][2]["usageAgeSeconds"] = 650
        state["claudeTelemetry"] = {"at": self.now, "lastCollectionMode": "telemetry",
                                    "payload": self.roster}
        self.assertEqual(("direct", ("3",)), self.d.claude_collection_mode(
            self.config, state, self.now, clock=FakeSchedulerClock(self.now, self.now)))

    def test_configured_credential_omitted_from_roster_still_gets_due_read(self):
        state = self.d.default_state()
        for slot in range(1, 5):
            self.seed(state, slot, self.now - (1300 if slot == 4 else 600))
        self.roster["accounts"] = self.roster["accounts"][:3]
        mode, slots, requests, snapshot = self.run_tick(state, self.now)
        self.assertEqual(("direct", ("4",), 1), (mode, slots, requests))
        self.assertEqual(self.now, state["probeLedger"]["claude"]["4"]["observed_at"])
        self.assertIn("4", [account.account_id for account in snapshot.accounts])
