#!/usr/bin/env python3
"""Regression coverage for Fable-wall capacity fallback recovery."""

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


NOW = datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc).timestamp()
RESET = NOW + 86400
UUID = "123e4567-e89b-12d3-a456-426614174000"
FABLE_WALL = (
    "You've reached your Fable limit. Run /usage-credits to continue or "
    "switch models with /model."
)
FABLE_FOOTER = (
    FABLE_WALL + "\n" + "─" * 40 + "\n❯\n" + "─" * 40
    + "\n  Fable 5.1 | ctx: 1k/1000k (1%) | main\n"
    + "  ⏸ plan mode on (shift+tab to cycle) · ← for agents\n"
)


class CapacityFallback0914Tests(SubswitchdTestCase):
    def _evaluation(self, account_id, fable, *, auth_dead=False, unknown=False):
        known = not unknown
        return self.d.AccountEvaluation(
            str(account_id), known, (fable / 95.0) if known else None,
            fable if known else None, fable >= 100.0,
            five_hour_percent=10.0, fable_percent=fable, auth_dead=auth_dead,
        )

    def _snapshot(self, usage, *, shared_weekly=None, stale=(), invalid=()):
        shared_weekly = shared_weekly or {}
        return self.d.ProviderSnapshot("claude", "1", tuple(
            self.d.AccountSnapshot(
                account_id,
                (
                    self.d.Window("five-hour", 10.0, self.d.WindowKind.FIVE_HOUR, RESET),
                    self.d.Window(
                        "weekly", shared_weekly.get(account_id, fable),
                        self.d.WindowKind.WEEKLY, RESET,
                    ),
                    self.d.Window("scoped:Fable", fable, self.d.WindowKind.WEEKLY, RESET),
                ),
                observed_at=NOW - (901 if account_id in stale else 5),
                probe_succeeded_at=NOW - (901 if account_id in stale else 5),
                valid_observation=account_id not in invalid,
                credential_usable=account_id not in invalid,
            )
            for account_id, fable in usage.items()
        ))

    def _identity_state(self, homes, snapshot):
        state = self.d.default_state()
        bindings = {}
        profiles = {}
        for account_id, home in homes.items():
            (Path(home) / ".claude.json").write_text(
                '{"hasCompletedOnboarding":true}', encoding="utf-8"
            )
            transcript = Path(home) / "projects" / "fixture" / (UUID + ".jsonl")
            transcript.parent.mkdir(parents=True, exist_ok=True)
            transcript.write_text('{"type":"summary"}\n', encoding="utf-8")
            digest = account_id * 64
            token = ("a" if account_id == "1" else account_id) * 64
            bindings[str(home)] = {"digest": digest, "accessTokenDigest": token}
            profiles[account_id] = {"digest": digest, "accessTokenDigest": token}
        # Account 4 has no currently authenticated profile proof.
        profiles.pop("4", None)
        state["claudeLaneBindings"] = bindings
        state["claudeLaneVerifiedProfiles"] = profiles
        state["snapshots"]["claude"] = self.d.snapshot_json(snapshot)
        return state

    def test_confirmed_fable_wall_prefers_reserve_then_uses_positive_peer(self):
        homes = {
            account_id: Path(self.tempdir.name) / ("claude-" + account_id)
            for account_id in ("1", "2", "3", "4", "5", "6", "7")
        }
        for home in homes.values():
            home.mkdir()
        usage = {
            "1": 100.0,  # source is exhausted
            "2": 92.0,   # 8% left: recovery fallback only
            "3": 100.0,  # no positive Fable capacity
            "4": 75.0,   # identity proof missing
            "5": 75.0,   # persisted observation stale
            "6": 75.0,   # auth-dead
            "7": 75.0,   # better than the reserve, preferred
        }
        selection = self._snapshot(usage)
        state = self._identity_state(homes, self._snapshot(usage, stale=("5",)))
        result = self.d.PolicyResult(
            (), self.d.PolicyState(auth_dead_accounts={"claude": {"6": {}}}),
            tuple(
                self._evaluation(account_id, fable, auth_dead=account_id == "6")
                for account_id, fable in usage.items()
            ),
        )
        hit = {
            "home": str(homes["1"]), "accountId": "1", "accountDigest": "1" * 64,
            "sessionId": UUID,
            "wallKind": "fable", "wallStatus": FABLE_WALL,
            "screenCapture": FABLE_FOOTER,
        }
        config = {"homes": [str(homes[str(i)]) for i in range(1, 8)],
                  "fableReserveFloorPct": 20}

        self.assertEqual("7", self.d._independent_claude_resume_target(
            result, config, hit, selection, state, NOW,
        ).account_id)

        # Once every reserve-preserving peer is unavailable, a confirmed Fable
        # wall may use the fresh independently authenticated peer with 8% left.
        state["snapshots"]["claude"] = self.d.snapshot_json(
            self._snapshot(usage, stale=("5", "7"))
        )
        fallback = self.d._independent_claude_resume_target(
            result, config, hit, selection, state, NOW,
        )
        self.assertIsNotNone(fallback)
        self.assertEqual("2", fallback.account_id)

        # A contradictory Opus footer and allocation migration never consume a
        # Fable reserve fallback; both retain the strict target contract.
        opus_hit = dict(hit, screenCapture=FABLE_FOOTER.replace("Fable 5.1", "Opus 5"))
        self.assertIsNone(self.d._independent_claude_resume_target(
            result, config, opus_hit, selection, state, NOW,
        ))
        self.assertIsNone(self.d._independent_claude_resume_target(
            result, dict(config, _allocationMigration=True), hit, selection, state, NOW,
        ))

    def test_above_threshold_same_pid_donor_does_not_require_onboarding(self):
        homes = {str(i): Path(self.tempdir.name) / ('donor-' + str(i)) for i in (1, 2)}
        for home in homes.values():
            home.mkdir()
        usage = {'1': 100.0, '2': 97.0}
        snapshot = self._snapshot(usage, shared_weekly={'2': 10.0})
        snapshot = self.d.dataclasses.replace(snapshot, accounts=tuple(
            self.d.dataclasses.replace(account, windows=tuple(
                self.d.dataclasses.replace(window, name={
                    'five-hour': 'fiveHour', 'weekly': 'sevenDay',
                }.get(window.name, window.name)) for window in account.windows))
            for account in snapshot.accounts))
        state = self._identity_state(homes, snapshot)
        homes['2'].joinpath('.claude.json').unlink()
        result = self.d.PolicyResult((), self.d.PolicyState(), tuple(
            self._evaluation(account, used) for account, used in usage.items()))
        hit = dict(home=str(homes['1']), accountId='1', accountDigest='1' * 64, sessionId=UUID,
                   wallKind='fable', wallStatus=FABLE_WALL, screenCapture=FABLE_FOOTER)
        config = {'homes': [str(homes['1']), str(homes['2'])], 'fableReserveFloorPct': 20}
        target = self.d._independent_claude_resume_target(
            result, config, hit, snapshot, state, NOW, required_models=('fable',),
            idle_homes={str(homes['2'])})
        self.assertIsNotNone(target)
        self.assertEqual('2', target.account_id)
        self.assertIsNone(self.d._independent_claude_resume_target(
            result, config, hit, snapshot, state, NOW))

    def test_a_depleted_preferred_peer_does_not_hide_a_fresh_reserve_peer(self):
        homes = {str(i): Path(self.tempdir.name) / ("depleted-home-%d" % i) for i in (1, 2, 3)}
        for home in homes.values():
            home.mkdir()
        selection = self._snapshot({"1": 100.0, "2": 70.0, "3": 75.0})
        state = self._identity_state(homes, self._snapshot({"1": 100.0, "2": 92.0, "3": 75.0}))
        result = self.d.PolicyResult((), self.d.PolicyState(), tuple(
            self._evaluation(a.account_id, a.windows[-1].used_percent) for a in selection.accounts))
        hit = {"home": str(homes["1"]), "accountId": "1", "accountDigest": "1" * 64,
               "sessionId": UUID,
               "wallKind": "fable", "wallStatus": FABLE_WALL, "screenCapture": FABLE_FOOTER}
        target = self.d._independent_claude_resume_target(
            result, {"homes": list(map(str, homes.values()))}, hit, selection, state, NOW)
        self.assertIsNotNone(target)
        self.assertEqual("3", target.account_id)

    def test_exhausted_opus_does_not_block_positive_fable_recovery(self):
        homes = {str(i): Path(self.tempdir.name) / ("scoped-home-%d" % i) for i in (1, 2)}
        for home in homes.values():
            home.mkdir()
        base = self._snapshot({"1": 100.0, "2": 97.0})
        selection = self.d.dataclasses.replace(base, accounts=tuple(
            self.d.dataclasses.replace(a, windows=a.windows + (
                self.d.Window("scoped:Opus", 100.0, self.d.WindowKind.WEEKLY, RESET),))
            for a in base.accounts))
        state = self._identity_state(homes, selection)
        policy = self.d.policy_config({}, None, "claude")
        result = self.d.PolicyResult((), self.d.PolicyState(), tuple(
            self.d.evaluate_account(a, policy, NOW) for a in selection.accounts))
        hit = {"home": str(homes["1"]), "accountId": "1", "accountDigest": "1" * 64,
               "sessionId": UUID,
               "wallKind": "fable", "wallStatus": FABLE_WALL, "screenCapture": FABLE_FOOTER}
        target = self.d._independent_claude_resume_target(
            result, {"homes": list(map(str, homes.values()))}, hit, selection, state, NOW)
        self.assertIsNotNone(target)
        self.assertEqual("2", target.account_id)

    def test_shared_weekly_pressure_can_use_capacity_with_large_fable_reserve(self):
        homes = {str(i): Path(self.tempdir.name) / ("weekly-home-%d" % i) for i in (1, 2)}
        for home in homes.values():
            home.mkdir()
        selection = self._snapshot({"1": 100.0, "2": 30.0}, shared_weekly={"2": 97.0})
        state = self._identity_state(homes, selection)
        policy = self.d.policy_config({}, None, "claude")
        result = self.d.PolicyResult((), self.d.PolicyState(), tuple(
            self.d.evaluate_account(account, policy, NOW) for account in selection.accounts))
        hit = {"home": str(homes["1"]), "accountId": "1", "accountDigest": "1" * 64,
               "sessionId": UUID,
               "wallKind": "fable", "wallStatus": FABLE_WALL, "screenCapture": FABLE_FOOTER}
        target = self.d._independent_claude_resume_target(
            result, {"homes": [str(homes["1"]), str(homes["2"])]}, hit, selection, state, NOW)
        self.assertIsNotNone(target)
        self.assertEqual("2", target.account_id)

    def test_confirmed_fable_wall_keeps_the_best_ranked_low_reserve_peer(self):
        homes = {
            account_id: Path(self.tempdir.name) / ("claude-" + account_id)
            for account_id in ("1", "2", "3")
        }
        for home in homes.values():
            home.mkdir()
        # Both peers are below the 20% reserve. The current rank puts 82%
        # used (18% left) ahead of 92% used (8% left).
        usage = {"1": 100.0, "2": 82.0, "3": 92.0}
        selection = self._snapshot(usage)
        state = self._identity_state(homes, selection)
        result = self.d.PolicyResult(
            (), self.d.PolicyState(),
            tuple(self._evaluation(account_id, fable) for account_id, fable in usage.items()),
        )
        hit = {
            "home": str(homes["1"]), "accountId": "1", "accountDigest": "1" * 64,
            "sessionId": UUID,
            "wallKind": "fable", "wallStatus": FABLE_WALL, "screenCapture": FABLE_FOOTER,
        }
        target = self.d._independent_claude_resume_target(
            result, {"homes": [str(homes[str(i)]) for i in range(1, 4)],
                     "fableReserveFloorPct": 20},
            hit, selection, state, NOW,
        )
        self.assertIsNotNone(target)
        self.assertEqual("2", target.account_id)

    def test_confirmed_fable_wall_uses_fresh_97_percent_capacity_only_as_last_resort(self):
        homes = {
            account_id: Path(self.tempdir.name) / ("claude-" + account_id)
            for account_id in ("1", "2", "3", "4", "5", "6")
        }
        for home in homes.values():
            home.mkdir()
        # Account 2 has 3% Fable and shared-weekly capacity left. All other
        # apparent peers are fully spent, auth-dead, stale, or unverified.
        usage = {"1": 100.0, "2": 97.0, "3": 100.0, "4": 80.0, "5": 80.0, "6": 80.0}
        selection = self._snapshot(usage)
        state = self._identity_state(
            homes, self._snapshot(usage, stale=("5",), invalid=("6",)),
        )
        result = self.d.PolicyResult(
            (), self.d.PolicyState(auth_dead_accounts={"claude": {"4": {}}}),
            tuple(
                self._evaluation(
                    account_id, fable, auth_dead=account_id == "4",
                    unknown=account_id == "6",
                )
                for account_id, fable in usage.items()
            ),
        )
        hit = {
            "home": str(homes["1"]), "accountId": "1", "accountDigest": "1" * 64,
            "sessionId": UUID,
            "wallKind": "fable", "wallStatus": FABLE_WALL, "screenCapture": FABLE_FOOTER,
        }
        original = next(item for item in result.accounts if item.account_id == "2")
        self.assertTrue(original.red)
        self.assertFalse(self.d._claude_resume_target_admissible(result, original))

        target = self.d._independent_claude_resume_target(
            result, {"homes": [str(homes[str(i)]) for i in range(1, 7)],
                     "fableReserveFloorPct": 20},
            hit, selection, state, NOW,
        )
        self.assertIsNotNone(target)
        self.assertEqual("2", target.account_id)
        # The recovery evaluator, rather than a red normal-policy evaluation,
        # is what downstream resume and its landing re-check receive.
        self.assertTrue(target.healthy)
        self.assertEqual(97.0, target.fable_percent)

    def test_fallback_landing_recheck_rejects_newly_spent_shared_weekly_capacity(self):
        selection = self._snapshot({"1": 100.0, "2": 97.0})
        state = self.d.default_state()
        state["snapshots"]["claude"] = self.d.snapshot_json(
            self._snapshot({"1": 100.0, "2": 97.0}, shared_weekly={"2": 100.0})
        )
        allowed, reason, headroom = self.d._claude_landing_fable_headroom(
            selection, state, {"fableReserveFloorPct": 20}, "2", NOW,
            minimum_fable_headroom=0.0,
            recovery_capacity_policy=self.d._claude_fable_recovery_policy(
                {"fableReserveFloorPct": 20}
            ),
        )
        self.assertFalse(allowed)
        self.assertEqual("landing-recovery-capacity-unusable", reason)
        self.assertEqual(3.0, headroom)

    def test_shadow_resume_reproves_positive_fallback_capacity(self):
        self._shadow_resume_capacity_case("fable")

    def test_dialog_shadow_resume_reproves_positive_fallback_capacity(self):
        self._shadow_resume_capacity_case("usage-limit-dialog-fable")

    def test_dialog_final_consumer_refuses_exhausted_landed_target(self):
        self._shadow_resume_capacity_case("usage-limit-dialog-fable", exhausted=True)

    def test_resume_replaces_low_headroom_landed_target_with_later_independent_peer(self):
        self._resume_landed_target_case()

    def test_resume_replaces_stale_landed_target_with_fresh_peer(self):
        self._resume_landed_target_case(generic_used=70.0, stale=("2",))

    def test_resume_replaces_unverified_landed_target_with_fresh_peer(self):
        self._resume_landed_target_case(generic_used=70.0, invalid=("2",))

    def _resume_landed_target_case(self, generic_used=87.0, stale=(), invalid=()):
        source = Path(self.tempdir.name) / "claude-1"; source.mkdir()
        generic = Path(self.tempdir.name) / "claude-2"; generic.mkdir()
        later = Path(self.tempdir.name) / "claude-3"; later.mkdir()
        usage = {"1": 100.0, "2": generic_used, "3": 75.0}
        selection = self._snapshot(usage)
        state = self._identity_state(
            {"1": source, "2": generic, "3": later},
            self._snapshot(usage, stale=stale, invalid=invalid),
        )
        result = self.d.PolicyResult(
            (), self.d.PolicyState(),
            tuple(self._evaluation(account_id, fable) for account_id, fable in usage.items()),
        )
        hit = {
            "pane": "%1", "pid": "77", "pids": ["77"], "claudePid": "77",
            "agentPid": "77", "agentStartedAt": 1.0, "home": str(source),
            "accountId": "1", "accountDigest": "1" * 64, "wallKind": "fable",
            "wallStatus": FABLE_WALL, "fingerprint": "fable-wall", "sessionId": UUID,
            "session": "work", "window": "work", "windowId": "@1", "cwd": "/work",
            "screenCapture": FABLE_FOOTER,
        }
        ready = self.d.ClaudeResumeReadiness(
            prompt_present=True, bare_prompt=True, spinner_absent=True,
            background_pending=False, expected_wall_current=True, pane_pid_pinned=True,
            agent_pid_pinned=True, agent_start_pinned=True, no_direct_children=True,
            target_home_exact=True, uuid_holder_in_pane_tree=True, pane_alive=True,
        )
        inventory = {
            "77": {"parent": "1", "argv": ["claude", "--resume", UUID,
                    "--model", "fable", "--permission-mode", "plan"],
                   "executable": "claude", "start_time": 1.0,
                   "environment": ["CLAUDE_CONFIG_DIR=" + str(source)],
                   "open_paths": ["/tmp/%s.jsonl" % UUID]},
        }
        with patch.object(self.d, "reconcile_claude_replacement_reservations"), \
             patch.object(self.d, "_claude_resume_readiness", return_value=ready), \
             patch.object(self.d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(self.d, "run_command", return_value=(0, "", "")):
            moved = self.d.resume_claude_panes(
                [hit], result,
                {"homes": [str(source), str(generic), str(later)],
                 "fableReserveFloorPct": 20,
                 "watcher": {"autoResume": True, "resumeMode": "shadow"}},
                state, NOW, True, self.log, landed_account="2",
                inventory_source=lambda: inventory, selection_snapshot=selection,
            )
        log_text = self.log.path.read_text(encoding="utf-8")
        self.assertEqual(1, len(moved), log_text)
        self.assertTrue(moved[0].startswith("%1 shadow"), moved)
        self.assertIn("home=%s→%s" % (source, later), log_text)
        self.assertEqual(1, state["operationalCounters"]["resume_shadow_would_act"])

    def _shadow_resume_capacity_case(self, kind, exhausted=False):
        source = Path(self.tempdir.name) / "claude-1"; source.mkdir()
        peer = Path(self.tempdir.name) / "claude-2"; peer.mkdir()
        usage = {"1": 100.0, "2": 100.0 if exhausted else 97.0}
        selection = self._snapshot(usage)
        state = self._identity_state({"1": source, "2": peer}, selection)
        result = self.d.PolicyResult(
            (), self.d.PolicyState(),
            (self._evaluation("1", 100.0),
             self.d.dataclasses.replace(self._evaluation("2", 100.0), score=0.1)
             if exhausted else self._evaluation("2", 97.0)),
        )
        hit = {
            "pane": "%1", "pid": "77", "pids": ["77"], "claudePid": "77",
            "agentPid": "77", "agentStartedAt": 1.0, "home": str(source),
            "accountId": "1", "accountDigest": "1" * 64, "wallKind": kind,
            "wallStatus": FABLE_WALL, "fingerprint": "fable-wall", "sessionId": UUID,
            "session": "work", "window": "work", "windowId": "@1", "cwd": "/work",
            "screenCapture": FABLE_FOOTER,
        }
        ready = self.d.ClaudeResumeReadiness(
            prompt_present=True, bare_prompt=True, spinner_absent=True,
            background_pending=False, expected_wall_current=True, pane_pid_pinned=True,
            agent_pid_pinned=True, agent_start_pinned=True, no_direct_children=True,
            target_home_exact=True, uuid_holder_in_pane_tree=True, pane_alive=True,
        )
        inventory = {
            "77": {"parent": "1", "argv": ["claude", "--resume", UUID,
                    "--model", "fable", "--permission-mode", "plan"],
                   "executable": "claude", "start_time": 1.0,
                   "environment": ["CLAUDE_CONFIG_DIR=" + str(source)],
                   "open_paths": ["/tmp/%s.jsonl" % UUID]},
        }
        with patch.object(self.d, "reconcile_claude_replacement_reservations"), \
             patch.object(self.d, "_claude_resume_readiness", return_value=ready), \
             patch.object(self.d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(self.d, "run_command", return_value=(0, "", "")):
            moved = self.d.resume_claude_panes(
                [hit], result,
                {"homes": [str(source), str(peer)], "fableReserveFloorPct": 20,
                 "watcher": {"autoResume": True, "resumeMode": "shadow"}},
                state, NOW, True, self.log, landed_account="2" if exhausted else None,
                inventory_source=lambda: inventory, selection_snapshot=selection,
            )
        if exhausted:
            self.assertEqual([], moved)
            self.assertIn("Fable", self.log.path.read_text(encoding="utf-8"))
            return
        self.assertEqual(1, len(moved), self.log.path.read_text(encoding="utf-8"))
        self.assertTrue(moved[0].startswith("%1 shadow"), moved)
        self.assertEqual(1, state["operationalCounters"]["resume_shadow_would_act"])
