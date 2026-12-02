#!/usr/bin/env python3
"""Automatic Claude replacement must not respawn into first-run onboarding."""

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


NOW = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc).timestamp()
RESET = NOW + 86400
UUID = "123e4567-e89b-12d3-a456-426614174000"
FABLE_WALL = "You've reached your Fable limit. Run /usage-credits to continue or switch models with /model."
FABLE_FOOTER = FABLE_WALL + "\n" + "─" * 40 + "\n❯\n" + "─" * 40 + "\n  Fable 5.1 | ctx: 1k/1000k (1%) | main\n"


class ResumeOnboarding0919Tests(SubswitchdTestCase):
    def _write_preferences(self, home, value=True):
        Path(home, ".claude.json").write_text(
            '{"hasCompletedOnboarding":true}' if value else '{}', encoding="utf-8"
        )

    def _snapshot(self):
        return self.d.ProviderSnapshot("claude", "1", tuple(
            self.d.AccountSnapshot(
                account_id,
                (
                    self.d.Window("fiveHour", used, self.d.WindowKind.FIVE_HOUR, RESET),
                    self.d.Window("sevenDay", used, self.d.WindowKind.WEEKLY, RESET),
                    self.d.Window("scoped:Fable", used, self.d.WindowKind.WEEKLY, RESET),
                ),
                observed_at=NOW - 5, probe_succeeded_at=NOW - 5,
                valid_observation=True, credential_usable=True,
            )
            for account_id, used in (("1", 100.0), ("2", 10.0), ("3", 20.0))
        ))

    def _result(self, *, second_healthy=True):
        second = self.d.AccountEvaluation(
            "2", second_healthy, 0.1 if second_healthy else None,
            10.0 if second_healthy else None, not second_healthy,
            five_hour_percent=10.0, fable_percent=10.0,
        )
        return self.d.PolicyResult((), self.d.PolicyState(), (
            self.d.AccountEvaluation(
                "1", True, float("inf"), 100.0, True,
                five_hour_percent=100.0, fable_percent=100.0,
            ),
            second,
            self.d.AccountEvaluation(
                "3", True, 0.2, 20.0, False,
                five_hour_percent=20.0, fable_percent=20.0,
            ),
        ))

    def _state(self, homes, snapshot):
        state = self.d.default_state()
        bindings, profiles = {}, {}
        for account_id, home in homes.items():
            digest = account_id * 64
            token = ("a" if account_id == "1" else account_id) * 64
            bindings[str(home)] = {
                "digest": digest, "accessTokenDigest": token,
                "credentialChangedAt": NOW - 10,
            }
            profiles[account_id] = {"digest": digest, "accessTokenDigest": token}
        state["claudeLaneBindings"] = bindings
        state["claudeLaneVerifiedProfiles"] = profiles
        state["snapshots"]["claude"] = self.d.snapshot_json(snapshot)
        return state

    def _hit(self, source):
        return {
            "pane": "%onboarding", "pid": "77", "pids": ["77"],
            "claudePid": "77", "agentPid": "77", "agentStartedAt": 1.0,
            "home": str(source), "accountId": "1", "accountDigest": "1" * 64,
            "wallKind": "fable", "wallStatus": FABLE_WALL,
            "fingerprint": "onboarding-wall", "sessionId": UUID,
            "session": "work", "window": "work", "windowId": "@1", "cwd": "/work",
            "screenCapture": FABLE_FOOTER,
        }

    def _homes(self):
        homes = {str(index): Path(self.tempdir.name) / ("claude-" + str(index))
                 for index in (1, 2, 3)}
        for home in homes.values():
            home.mkdir()
            transcript = home / "projects" / "fixture" / (UUID + ".jsonl")
            transcript.parent.mkdir(parents=True)
            transcript.write_text('{"type":"summary"}\n', encoding="utf-8")
        self._write_preferences(homes["1"])
        return homes

    def test_independent_picker_skips_healthy_uninitialized_peer_for_ready_later_home(self):
        homes = self._homes()
        self._write_preferences(homes["3"])
        snapshot = self._snapshot()
        target = self.d._independent_claude_resume_target(
            self._result(), {"homes": [str(homes[str(index)]) for index in (1, 2, 3)]},
            self._hit(homes["1"]), snapshot, self._state(homes, snapshot), NOW,
        )
        self.assertIsNotNone(target)
        self.assertEqual("3", target.account_id)

    def test_generic_landed_target_also_falls_through_to_ready_later_home(self):
        homes = self._homes()
        self._write_preferences(homes["3"])
        snapshot, state = self._snapshot(), self._state(homes, self._snapshot())
        inventory = {
            "77": {
                "parent": "1", "argv": ["claude", "--resume", UUID,
                                            "--model", "claude-fable-5-1"],
                "executable": "claude", "start_time": 1.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + str(homes["1"])],
                "open_paths": ["/tmp/%s.jsonl" % UUID],
            },
        }
        ready = self.d.ClaudeResumeReadiness(
            prompt_present=True, bare_prompt=True, spinner_absent=True,
            background_pending=False, expected_wall_current=True,
            pane_pid_pinned=True, agent_pid_pinned=True, agent_start_pinned=True,
            no_direct_children=True, target_home_exact=True,
            uuid_holder_in_pane_tree=True, pane_alive=True,
        )
        with patch.object(self.d, "reconcile_claude_replacement_reservations"), \
             patch.object(self.d, "_claude_resume_readiness", return_value=ready), \
             patch.object(self.d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(self.d, "run_command", return_value=(0, "", "")):
            moved = self.d.resume_claude_panes(
                [self._hit(homes["1"])], self._result(),
                {"homes": [str(homes[str(index)]) for index in (1, 2, 3)],
                 "fableReserveFloorPct": 20,
                 "watcher": {"autoResume": True, "resumeMode": "shadow"}},
                state, NOW, True, self.log, landed_account="2",
                inventory_source=lambda: inventory, selection_snapshot=snapshot,
            )
        self.assertEqual(1, len(moved), self.log.path.read_text(encoding="utf-8"))
        self.assertIn("home=%s→%s" % (homes["1"], homes["3"]),
                      self.log.path.read_text(encoding="utf-8"))

    def test_all_unready_targets_defer_with_specific_reason_without_restart(self):
        homes = self._homes()
        snapshot, state = self._snapshot(), self._state(homes, self._snapshot())
        commands = []
        with patch.object(self.d, "reconcile_claude_replacement_reservations"), \
             patch.object(self.d, "claude_resume_uuid", return_value=("argv", UUID)), \
             patch.object(self.d, "_direct_process_birth", return_value=("present", 1.0)), \
             patch.object(self.d, "run_command", side_effect=lambda argv, **_k: commands.append(argv) or (0, "", "")):
            moved = self.d.resume_claude_panes(
                [self._hit(homes["1"])], self._result(),
                {"homes": [str(homes[str(index)]) for index in (1, 2, 3)],
                 "watcher": {"autoResume": True, "resumeMode": "enforce"}},
                state, NOW, True, self.log, landed_account="2",
                inventory_source=lambda: {}, selection_snapshot=snapshot,
            )
        self.assertEqual([], moved)
        self.assertEqual("target-interactive-preferences-missing",
                         state["claudePanes"]["%onboarding"]["resumeDeferredReason"])
        self.assertFalse(any(command[:2] in (("tmux", "new-window"), ("tmux", "new-session"))
                             for command in commands))

    def test_missing_malformed_and_unreadable_preferences_are_unknown(self):
        home = Path(self.tempdir.name) / "target"; home.mkdir()
        self.assertEqual((False, "target-interactive-preferences-missing"),
                         self.d._claude_automatic_replacement_home_ready(str(home)))
        home.joinpath(".claude.json").write_text("{", encoding="utf-8")
        self.assertEqual((False, "target-interactive-preferences-malformed"),
                         self.d._claude_automatic_replacement_home_ready(str(home)))
        with patch.object(Path, "read_text", side_effect=OSError("fixture unreadable")):
            self.assertEqual((False, "target-interactive-preferences-unreadable"),
                             self.d._claude_automatic_replacement_home_ready(str(home)))

    def test_existing_global_home_landing_reaches_its_original_safety_checks(self):
        state = self.d.default_state()
        hit = dict(pane='%global', home=str(Path(self.tempdir.name) / '.claude'),
                   accountId='1', sessionId=UUID, agentPid='77', agentStartedAt=1.0)
        with patch.object(self.d, 'reconcile_claude_replacement_reservations'), \
             patch.object(self.d, 'claude_resume_uuid', return_value=('fixture', UUID)), \
             patch.object(self.d, '_authorize_claude_resume_observation', return_value=False) as authorize, \
             patch.object(self.d, '_claude_automatic_replacement_home_ready') as readiness, \
             patch.object(self.d, 'run_command') as command:
            self.d.resume_claude_panes(
                [hit], self._result(), {'watcher': {'autoResume': True, 'resumeMode': 'enforce'}},
                state, NOW, True, self.log, landed_account='2', inventory_source=lambda: {})
        authorize.assert_called_once()
        readiness.assert_not_called()
        command.assert_not_called()
        self.assertNotIn('resumeDeferredReason', state['claudePanes']['%global'])

    def test_invalid_utf8_preferences_are_malformed_not_a_resume_pass_failure(self):
        home = Path(self.tempdir.name) / "invalid-encoding"; home.mkdir()
        home.joinpath(".claude.json").write_bytes(b"\xff")
        self.assertEqual((False, "target-interactive-preferences-malformed"),
                         self.d._claude_automatic_replacement_home_ready(str(home)))

    def test_initialized_peer_without_quota_remains_ineligible(self):
        homes = self._homes()
        self._write_preferences(homes["2"])
        snapshot = self._snapshot()
        result = self.d.PolicyResult((), self.d.PolicyState(), (
            self._result(second_healthy=False).accounts[0],
            self._result(second_healthy=False).accounts[1],
        ))
        target = self.d._independent_claude_resume_target(
            result, {"homes": [str(homes["1"]), str(homes["2"])]},
            self._hit(homes["1"]), snapshot, self._state(
                {"1": homes["1"], "2": homes["2"]},
                self.d.ProviderSnapshot("claude", "1", snapshot.accounts[:2]),
            ), NOW,
        )
        self.assertIsNone(target)

    def test_same_pid_exchange_can_use_uninitialized_donor_home(self):
        homes = self._homes()
        snapshot = self._snapshot()
        target = self.d._independent_claude_resume_target(
            self._result(), {"homes": [str(homes[str(index)]) for index in (1, 2, 3)]},
            self._hit(homes["1"]), snapshot, self._state(homes, snapshot), NOW,
            required_models=("fable",), idle_homes={str(homes["2"])},
        )
        self.assertIsNotNone(target)
        self.assertEqual("2", target.account_id)
