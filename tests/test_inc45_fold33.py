#!/usr/bin/env python3
"""Regression proof for fold 33: Claude's real session wall is authoritative."""

import contextlib
import io
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tests.network_guard_bootstrap import clear_guarded_accesses, guarded_accesses
from tests.test_subswitchd_unit import SubswitchdTestCase


class ClaudeRealWallSignatureTests(SubswitchdTestCase):
    NOW = datetime(2026, 9, 3, 12, 20, tzinfo=timezone.utc).timestamp()
    RESET = datetime(2026, 9, 3, 14, 30, tzinfo=timezone.utc).timestamp()

    @staticmethod
    def _capture(prefix="", apostrophe="'"):
        return (
            "%sYou%sve hit your session limit · resets 4:30pm "
            "(Europe/Berlin)\n"
            "%s/usage-credits to finish what you%cre working on.\n"
            "❯\n"
        ) % (prefix, apostrophe, prefix, apostrophe)

    @staticmethod
    def _listing():
        return "%9\t77\tclaude\t100\tforge\tshell-152002\t/work\t@1\tforge-shell forge\n"

    def _scan(self, capture, state=None, config=None, pane_inventory=None, now=None):
        state = state or self.daemon.default_state()

        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, self._listing(), ""
            if arguments[1] == "capture-pane":
                return 0, capture, ""
            return 0, "", ""

        info = {
            "home": "/claude/active", "pids": ["77"], "claudePid": "77",
            "directChildPids": [], "sessionId": "", "sessionIdSource": "",
        }
        with patch.object(self.daemon, "run_command", side_effect=command), patch.object(
            self.daemon, "_pane_claude_info", return_value=info
        ), patch.object(self.daemon, "claude_live_uuid", return_value=("", None)):
            hits = self.daemon.scan_claude_panes(
                state, self.NOW if now is None else now, self.log,
                config=config or {},
                pane_inventory=pane_inventory,
            )
        return state, hits

    def test_real_product_pair_top_level_and_tree_prefix_both_apostrophes(self):
        for prefix in ("", "└ ", "╰ "):
            for apostrophe in ("'", "’"):
                with self.subTest(prefix=prefix, apostrophe=apostrophe):
                    state, hits = self._scan(self._capture(prefix, apostrophe))
                    self.assertEqual(1, len(hits))
                    self.assertEqual(self.RESET, hits[0]["resetsAt"])
                    self.assertEqual("session", hits[0]["wallKind"])
                    self.assertIn("limitHits=1", self.log.path.read_text())
                    self.assertEqual(
                        1, state["operationalCounters"]["claude_wall_hits"]
                    )
                    snapshot = self.daemon.ProviderSnapshot(
                        "claude", "1", (self.daemon.AccountSnapshot("1"),)
                    )
                    self.daemon.apply_claude_wall_hits(
                        snapshot, hits, {"homes": ["/claude/active"]}, state
                    )
                    self.assertEqual(
                        self.RESET,
                        state["providers"]["claude"]["walled"][
                            "/claude/active"
                        ]["resetAt"],
                    )

    def test_model_scoped_fable_banner_is_a_wall(self):
        """The old CLAUDE_LIMIT_RE listed no model form, so Fable walls were invisible."""

        fixture = (
            Path(__file__).resolve().parent / "fixtures"
            / "claude-fable-model-banner.txt"
        ).read_text(encoding="utf-8")
        for prefix in ("", "└ "):
            with self.subTest(prefix=prefix):
                capture = "".join(
                    prefix + line + "\n" for line in fixture.splitlines()
                ) + "❯\n"
                state, hits = self._scan(capture)
                self.assertEqual(1, len(hits))
                self.assertEqual("fable", hits[0]["wallKind"])
                self.assertEqual(self.RESET, hits[0]["resetsAt"])
                self.assertEqual(
                    1, state["operationalCounters"]["claude_wall_hits"]
                )

    def test_real_product_text_inside_agent_prose_is_not_status(self):
        capture = (
            "The pane printed: You've hit your session limit · resets 4:30pm "
            "(Europe/Berlin)\n"
            "/usage-credits to finish what you're working on.\n"
            "I will explain why this happened.\n❯\n"
        )
        _, hits = self._scan(capture)
        self.assertEqual([], hits)

    def test_expired_banner_in_scrollback_does_not_relatch_as_tomorrow(self):
        state, hits = self._scan(self._capture())
        self.assertEqual(1, len(hits))
        state, hits = self._scan(self._capture(), state=state, now=self.RESET)
        self.assertEqual([], hits)
        state, hits = self._scan(
            self._capture(), state=state, now=self.RESET + 60
        )
        self.assertEqual([], hits)
        self.assertEqual(1, state["operationalCounters"]["claude_wall_hits"])

    def test_configured_signature_table_is_used_by_watcher_and_stuck_detector(self):
        config = {
            "watcher": {
                "claudeWallSignatures": [
                    "You've hit your session limit · resets <time> (<TZ>)"
                ]
            }
        }
        inventory = []
        state, hits = self._scan(
            self._capture(), config=config, pane_inventory=inventory
        )
        self.assertEqual(1, len(hits))
        pane = {**inventory[0], "provider": "claude"}
        self.assertEqual([], self.daemon.evaluate_stuck_panes(
            config, state, [pane], self.NOW, self.log, False,
        ))
        stuck = self.daemon.evaluate_stuck_panes(
            config, state, [pane], self.NOW + 601, self.log, False,
        )
        self.assertEqual(1, len(stuck))
        self.assertEqual("shadow: would resume", stuck[0]["tried"])


class ClaudeWalledAccountPolicyTests(SubswitchdTestCase):
    NOW = 1_788_438_000.0
    RESET = NOW + 7_800.0

    def _account(self, ident, five=10.0, weekly=20.0, scoped=30.0):
        return self.daemon.AccountSnapshot(
            ident,
            (
                self.daemon.Window(
                    "fiveHour", five, self.daemon.WindowKind.FIVE_HOUR,
                    self.RESET,
                ),
                self.daemon.Window(
                    "sevenDay", weekly, self.daemon.WindowKind.WEEKLY,
                    self.RESET + 86_400,
                ),
                self.daemon.Window(
                    "scoped:Fable", scoped, self.daemon.WindowKind.WEEKLY,
                    self.RESET + 86_400,
                ),
            ),
            self.NOW,
            credential_usable=True,
        )

    def test_active_walled_account_rotates_same_tick_and_latches_until_reset(self):
        snapshot = self.daemon.ProviderSnapshot(
            "claude", "1", (self._account("1"), self._account("2", five=5.0))
        )
        walled = self.daemon.dataclasses.replace(
            snapshot,
            accounts=(
                self.daemon.dataclasses.replace(
                    snapshot.accounts[0], limit_observed=True,
                    limit_resets_at=self.RESET,
                ),
                snapshot.accounts[1],
            ),
            hard_limit_observed=True,
        )
        result = self.daemon.evaluate(
            walled, self.daemon.PolicyState(),
            self.daemon.PolicyConfig(harvest_enabled=False), self.NOW,
        )
        switches = [
            item for item in result.decisions
            if isinstance(item, self.daemon.SwitchDecision)
        ]
        self.assertEqual([("1", "2")], [
            (item.from_account_id, item.to_account_id) for item in switches
        ])
        self.assertEqual(self.RESET, result.next_state.exhausted["1"]["resetAt"])
        self.assertEqual("provider-wall", result.next_state.exhausted["1"]["reason"])

    def test_all_walled_accounts_emits_explicit_no_rotation_decision(self):
        accounts = tuple(
            self.daemon.dataclasses.replace(
                self._account(ident), limit_observed=True,
                limit_resets_at=self.RESET,
            )
            for ident in ("1", "2")
        )
        result = self.daemon.evaluate(
            self.daemon.ProviderSnapshot("claude", "1", accounts, True),
            self.daemon.PolicyState(),
            self.daemon.PolicyConfig(harvest_enabled=False), self.NOW,
        )
        self.assertEqual([], [
            item for item in result.decisions
            if isinstance(item, self.daemon.SwitchDecision)
        ])
        self.assertIn(
            "all configured Claude homes are walled; no rotation",
            [item.reason for item in result.decisions],
        )

    def test_walled_account_incident_opens_once_with_shadow_remedy_and_resolves_at_reset(self):
        state = self.daemon.default_state()
        hit = {
            "pane": "%9", "session": "shell-152002", "accountId": "2",
            "home": "/claude/two", "fingerprint": "wall-1",
            "resetsAt": self.RESET,
        }
        state["claudePanes"]["%9"] = {
            "shadowManualRemedy": "forge-resume shell-152002"
        }
        with self.capture_alert_deliveries() as (messages, _commands):
            self.daemon.evaluate_wall_incidents(
                state, [hit], [], self.NOW, self.log, True,
                hostname="internal-workflow",
            )
            state["claudePanes"]["%9"]["lastResumeAt"] = self.NOW + 60
            self.daemon.evaluate_wall_incidents(
                state, [hit], [], self.NOW + 60, self.log, True,
                hostname="internal-workflow", claude_landed=True,
            )
            iid = self.daemon.incident_id(
                "claude", "/claude/two", "walled-account"
            )
            self.assertEqual("open", state["incidents"][iid]["status"])
            self.daemon.evaluate_wall_incidents(
                state, [], [], self.RESET, self.log, True,
                hostname="internal-workflow",
            )
        self.assertEqual("resolved", state["incidents"][iid]["status"])
        self.assertEqual(2, len(messages))
        self.assertIn("kind=walled-account", messages[0])
        self.assertIn("sessions on this home: shell-152002", messages[0])
        self.assertIn("resume elsewhere: forge-resume shell-152002", messages[0])

    def test_walled_accounts_gauge_counts_distinct_unexpired_homes(self):
        state = self.daemon.default_state()
        policy_state = self.daemon.PolicyState(walled={
            "/claude/one": {"resetAt": self.RESET},
            "/claude/two": {"resetAt": self.NOW - 1},
        })
        self.daemon.update_claude_wall_gauge(state, policy_state, self.NOW)
        self.assertEqual(
            1, state["operationalCounters"]["claude_walled_accounts_now"]
        )

    def test_walled_home_survives_restart_and_control_owned_merge(self):
        state = self.daemon.default_state()
        state["providers"]["claude"]["walled"] = {
            "/claude/two": {
                "accountId": "2", "observedAt": self.NOW,
                "resetAt": self.RESET, "reason": "provider-wall",
            }
        }
        restarted = json.loads(json.dumps(state))
        self.assertEqual(
            self.RESET,
            self.daemon.policy_state(
                restarted["providers"]["claude"]
            ).walled["/claude/two"]["resetAt"],
        )

        disk = self.daemon.default_state()
        disk["providers"]["claude"]["walled"] = {
            "/claude/two": {
                "accountId": "2", "observedAt": self.NOW + 1,
                "resetAt": self.RESET + 60, "reason": "provider-wall",
            }
        }
        self.daemon.merge_control_owned_state(state, disk)
        self.assertEqual(
            self.RESET + 60,
            state["providers"]["claude"]["walled"]["/claude/two"]["resetAt"],
        )
        self.assertIn(
            "providers.*.walled", self.daemon.CONTROL_OWNED_STATE_MERGE_TABLE
        )


class ClaudeObservationEvidenceTests(SubswitchdTestCase):
    NOW = 1_788_438_000.0

    def _collect(self, usage):
        payload = {
            "activeAccountNumber": 1,
            "accounts": [{
                "number": 1, "usageStatus": "ok", "usageAgeSeconds": 0,
                "usage": usage,
            }],
        }
        with patch.object(
            self.daemon, "_run_claude_roster",
            return_value=(0, json.dumps(payload), ""),
        ):
            return self.daemon.collect_claude(
                {"directFallback": False, "planGuard": False},
                self.NOW, self.log,
            )

    def test_zero_percent_null_reset_observation_is_known(self):
        snapshot = self._collect({
            "fiveHour": {"pct": 0.0, "resetsAt": None},
            "sevenDay": {"pct": 0.0, "resetsAt": None},
        })
        evaluation = self.daemon.evaluate_account(
            snapshot.accounts[0], self.daemon.PolicyConfig(), self.NOW
        )
        self.assertTrue(evaluation.known)
        self.assertTrue(evaluation.healthy)

    def test_any_window_without_reset_time_makes_observation_unknown(self):
        reset = "2026-09-03T16:30:00+00:00"
        snapshot = self._collect({
            "fiveHour": {"pct": 10.0, "resetsAt": reset},
            "sevenDay": {"pct": 20.0, "resetsAt": None},
        })
        evaluation = self.daemon.evaluate_account(
            snapshot.accounts[0], self.daemon.PolicyConfig(), self.NOW
        )
        self.assertFalse(evaluation.known)
        self.assertIn("reset", evaluation.unknown_reason)

    def test_scoped_window_at_96_crosses_threshold_even_when_five_hour_is_10(self):
        reset = "2026-09-04T16:30:00+00:00"
        snapshot = self._collect({
            "fiveHour": {"pct": 10.0, "resetsAt": reset},
            "sevenDay": {"pct": 20.0, "resetsAt": reset},
            "scoped": [{"name": "Fable", "pct": 96.0, "resetsAt": reset}],
        })
        evaluation = self.daemon.evaluate_account(
            snapshot.accounts[0], self.daemon.PolicyConfig(), self.NOW
        )
        self.assertTrue(evaluation.known)
        self.assertEqual(96.0, evaluation.scoped_percent)
        self.assertGreaterEqual(evaluation.score, 1.0)


class FableEssentialModelTests(SubswitchdTestCase):
    """Fable decides which admissible account wins, and guards a fleet reserve."""

    NOW = 1_788_438_000.0
    DAY = 86_400.0

    def _account(self, ident, five=10.0, weekly=10.0, fable=None, other=None,
                 weekly_resets_at=None):
        windows = [
            self.daemon.Window(
                "fiveHour", five, self.daemon.WindowKind.FIVE_HOUR,
                self.NOW + 3_600.0,
            ),
            self.daemon.Window(
                "sevenDay", weekly, self.daemon.WindowKind.WEEKLY,
                weekly_resets_at
                if weekly_resets_at is not None else self.NOW + 7 * self.DAY,
            ),
        ]
        if other is not None:
            windows.append(self.daemon.Window(
                "scoped:Opus", other, self.daemon.WindowKind.WEEKLY, None,
            ))
        if fable is not None:
            windows.append(self.daemon.Window(
                "scoped:Fable", fable, self.daemon.WindowKind.WEEKLY, None,
            ))
        return self.daemon.AccountSnapshot(
            ident, tuple(windows), self.NOW, credential_usable=True,
        )

    def _evaluate(self, active, *accounts, config=None):
        return self.daemon.evaluate(
            self.daemon.ProviderSnapshot("claude", active, accounts),
            self.daemon.PolicyState(),
            config or self.daemon.PolicyConfig(harvest_enabled=False),
            self.NOW,
        )

    def test_pressure_target_prefers_fable_headroom_over_soonest_weekly_reset(self):
        """Use-it-or-lose-it must not park the fleet on a Fable-spent account."""

        result = self._evaluate(
            "1",
            self._account("1", five=96.0),
            # Expiring weekly quota, but almost no Fable left.
            self._account(
                "2", fable=90.0, weekly_resets_at=self.NOW + 3_600.0,
            ),
            # Distant weekly reset, Fable wide open.
            self._account(
                "3", fable=5.0, weekly_resets_at=self.NOW + 6 * self.DAY,
            ),
        )
        switches = [
            item for item in result.decisions
            if isinstance(item, self.daemon.SwitchDecision)
        ]
        self.assertEqual([("1", "3")], [
            (item.from_account_id, item.to_account_id) for item in switches
        ])

    def test_fable_headroom_never_outranks_being_able_to_serve(self):
        """A Fable-fresh account whose session is spent is still the worse target."""

        result = self._evaluate(
            "1",
            self._account("1", five=96.0),
            self._account("2", five=96.0, fable=0.0),
            self._account("3", five=5.0, fable=80.0),
        )
        switches = [
            item for item in result.decisions
            if isinstance(item, self.daemon.SwitchDecision)
        ]
        self.assertEqual(["3"], [item.to_account_id for item in switches])

    def test_all_red_ladder_rides_the_account_with_the_most_fable_left(self):
        """Equally serviceable reds: Fable decides, not the arbitrary account id."""

        result = self._evaluate(
            "1",
            self._account("1", five=90.0, weekly=50.0, other=99.0, fable=50.0),
            self._account("2", five=10.0, weekly=50.0, other=96.0, fable=90.0),
            self._account("3", five=10.0, weekly=50.0, other=96.0, fable=10.0),
        )
        switches = [
            item for item in result.decisions
            if isinstance(item, self.daemon.SwitchDecision)
        ]
        self.assertEqual(["3"], [item.to_account_id for item in switches])

    def test_fleet_fable_reserve_incident_opens_below_floor_and_resolves_above(self):
        state = self.daemon.default_state()
        config = self.daemon.PolicyConfig(harvest_enabled=False)
        self.assertEqual(20.0, config.fable_reserve_floor_pct)
        iid = self.daemon.incident_id("claude", "fleet", "fable-reserve")
        spent = self._evaluate(
            "1",
            self._account("1", fable=95.0),
            self._account("2", fable=92.0),
        )
        with self.capture_alert_deliveries() as (messages, _commands):
            self.daemon.evaluate_fable_reserve_incident(
                state, spent, config, self.NOW, self.log, True,
            )
            self.assertEqual("open", state["incidents"][iid]["status"])
            # A second tick under the floor must not re-alert.
            self.daemon.evaluate_fable_reserve_incident(
                state, spent, config, self.NOW + 60, self.log, True,
            )
            recovered = self._evaluate(
                "1",
                self._account("1", fable=60.0),
                self._account("2", fable=60.0),
            )
            self.daemon.evaluate_fable_reserve_incident(
                state, recovered, config, self.NOW + 120, self.log, True,
            )
        self.assertEqual("resolved", state["incidents"][iid]["status"])
        self.assertEqual(2, len(messages))
        self.assertIn("kind=fable-reserve", messages[0])
        self.assertIn("13%", messages[0])
        self.assertIn("below the reserve floor 20%", messages[0])

    def test_fable_reserve_ignores_accounts_policy_cannot_route_to(self):
        """Headroom on an auth-dead account is not headroom the fleet can use."""

        result = self._evaluate(
            "1",
            self._account("1", fable=96.0),
            self._account("2", fable=0.0),
        )
        dead = self.daemon.dataclasses.replace(
            result,
            next_state=self.daemon.dataclasses.replace(
                result.next_state, auth_dead_accounts={"claude": {"2": True}},
            ),
        )
        headroom, admissible = self.daemon.fable_reserve(dead)
        self.assertEqual(("1",), admissible)
        self.assertEqual(4.0, headroom)

    def test_fleet_with_nothing_to_route_to_does_not_add_a_second_alert(self):
        state = self.daemon.default_state()
        config = self.daemon.PolicyConfig(harvest_enabled=False)
        result = self._evaluate("1", self._account("1", fable=99.0))
        dead = self.daemon.dataclasses.replace(
            result,
            next_state=self.daemon.dataclasses.replace(
                result.next_state, auth_dead_accounts={"claude": {"1": True}},
            ),
        )
        with self.capture_alert_deliveries() as (messages, _commands):
            self.daemon.evaluate_fable_reserve_incident(
                state, dead, config, self.NOW, self.log, True,
            )
        self.assertEqual([], messages)
        self.assertEqual({}, state["incidents"])

    def test_fable_reserve_floor_is_configurable(self):
        config = self.daemon.policy_config(
            {"fableReserveFloorPct": 45}, {}, "claude",
        )
        self.assertEqual(45.0, config.fable_reserve_floor_pct)


class Fold33WholeTickAccessGuardTests(SubswitchdTestCase):
    def test_whole_tick_with_enabled_providers_uses_only_fixture_accesses(self):
        fixture_root = Path(self.tempdir.name)
        claude_homes = [fixture_root / ".claude-one", fixture_root / ".claude-two"]
        codex_homes = [fixture_root / ".codex-one", fixture_root / ".codex-two"]
        for home in claude_homes + codex_homes:
            home.mkdir(mode=0o700)
        for index, home in enumerate(claude_homes, start=1):
            credential = home / ".credentials.json"
            credential.write_text(json.dumps({"claudeAiOauth": {
                "accessToken": "claude-access-%d" % index,
                "refreshToken": "claude-refresh-%d" % index,
            }}), encoding="utf-8")
            os.chmod(credential, 0o600)
        for index, home in enumerate(codex_homes, start=1):
            credential = home / "auth.json"
            credential.write_text(json.dumps({"tokens": {
                "access_token": "codex-access-%d" % index,
                "refresh_token": "codex-refresh-%d" % index,
                "account_id": "codex-account-%d" % index,
            }}), encoding="utf-8")
            os.chmod(credential, 0o600)

        roster = {
            "activeAccountNumber": 1,
            "accounts": [{
                "number": index,
                "email": "claude-%d@example.test" % index,
                "usageStatus": "ok",
                "usageAgeSeconds": 0,
                "usage": {
                    "fiveHour": {
                        "pct": 10, "resetsAt": "2030-01-01T00:00:00Z",
                    },
                    "sevenDay": {
                        "pct": 20, "resetsAt": "2030-01-08T00:00:00Z",
                    },
                },
            } for index in (1, 2)],
        }
        fixture_inventory = {
            "77": {
                "executable": "claude",
                "argv": ["claude"],
                "environment": ["CLAUDE_CONFIG_DIR=%s" % claude_homes[0]],
                "open_paths": [],
            },
            "88": {
                "executable": "codex",
                "argv": ["codex"],
                "environment": ["CODEX_HOME=%s" % codex_homes[0]],
                "open_paths": [],
            },
        }
        fixture_subprocess_calls = []
        fixture_http_calls = []

        def fixture_run(arguments, **kwargs):
            del kwargs
            command = [str(item) for item in arguments]
            fixture_subprocess_calls.append(command)
            if command[:2] == ["tmux", "list-panes"]:
                template = command[command.index("-F") + 1]
                if "pane_current_path" in template:
                    output = (
                        "%claude\t77\tclaude\t10\tfixture\tagent\t/work\t@1\t"
                        "forge-shell forge\n"
                    )
                else:
                    output = "%codex\tcodex\t88\t10\tfixture\n"
                return subprocess.CompletedProcess(command, 0, output, "")
            if command[:2] == ["tmux", "capture-pane"]:
                return subprocess.CompletedProcess(command, 0, "Ready\n❯\n", "")
            if (
                len(command) >= 4
                and command[1].endswith("claude_pointer.py")
                and command[2:] == ["roster", "--json"]
            ):
                return subprocess.CompletedProcess(
                    command, 0, json.dumps(roster), ""
                )
            raise AssertionError("unexpected fixture subprocess: %r" % command)

        class FixtureResponse:
            def __init__(self, payload):
                self.payload = payload

            def read(self):
                return self.payload

            def __enter__(self):
                return self

            def __exit__(self, *unused):
                del unused
                return False

        def fixture_urlopen(request, timeout=None):
            del timeout
            fixture_http_calls.append(request.full_url)
            return FixtureResponse(json.dumps({"rate_limit": {
                "primary_window": {
                    "used_percent": 15,
                    "limit_window_seconds": 604800,
                    "reset_at": 2_000_100_000,
                },
                "allowed": True,
            }}).encode("utf-8"))

        config = {
            "enforce": False,
            "notify": False,
            "alerts": {"rawClaudeProcesses": False},
            "dailyProof": {"enabled": False},
            "claude": {
                "enabled": True,
                "homes": [str(home) for home in claude_homes],
                "identityGuard": False,
                "directFallback": False,
                "planGuard": False,
                "invisibleAccountNotify": False,
                "unusableFleetNotify": False,
            },
            "codex": {
                "enabled": True,
                "homes": [str(home) for home in codex_homes],
                "configGuard": False,
                "computerUseCanary": False,
                "planGuard": False,
                "deadAuthNotify": False,
                "unusableFleetNotify": False,
            },
        }
        state = self.daemon.default_state()
        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(
            self.daemon.STATE_PATH,
            json.dumps(state, indent=2, sort_keys=True) + "\n",
        )
        self.daemon.atomic_write(
            self.daemon.CONFIG_ROOT / "codex-current",
            str(codex_homes[0].resolve()) + "\n",
        )
        self.daemon.atomic_write(
            self.daemon.CONFIG_ROOT / "claude-current",
            str(claude_homes[0].resolve()) + "\n",
        )
        clock = self.daemon.Clock(
            now_wall=lambda: 2_000_000_000.0,
            now_mono=lambda: 10_000.0,
            boot_id="fixture-boot",
        )
        clear_guarded_accesses()
        with patch.object(
            self.daemon.subprocess, "run", side_effect=fixture_run,
        ), patch.object(
            self.daemon.urllib.request, "urlopen", side_effect=fixture_urlopen,
        ), contextlib.redirect_stdout(io.StringIO()):
            summary = self.daemon.tick(
                config, state, True, self.log, force_probes=True, clock=clock,
                inventory_source=lambda: fixture_inventory,
            )

        self.assertEqual(
            {"claude", "codex"},
            {decision["provider"] for decision in summary["decisions"]},
        )
        self.assertEqual((), guarded_accesses())
        self.assertTrue(
            any(
                call[:2] == ["tmux", "list-panes"]
                for call in fixture_subprocess_calls
            )
        )
        self.assertTrue(
            any(
                call[:2] == ["tmux", "capture-pane"]
                for call in fixture_subprocess_calls
            ),
            fixture_subprocess_calls,
        )
        self.assertTrue(any(
            "claude_pointer.py roster --json" in " ".join(call)
            for call in fixture_subprocess_calls
        ))
        self.assertEqual(2, len(fixture_http_calls))
