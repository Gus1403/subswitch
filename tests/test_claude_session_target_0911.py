#!/usr/bin/env python3
"""Regression coverage for per-pane Claude Fable resume targeting."""

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from tests.test_subswitchd_unit import SubswitchdTestCase


NOW = datetime(2026, 9, 11, 12, 0, tzinfo=timezone.utc).timestamp()
RESET = NOW + 86400
UUID = "123e4567-e89b-12d3-a456-426614174000"
FABLE_WALL = (
    "You've reached your Fable limit. Run /usage-credits to continue or "
    "switch models with /model."
)


class ClaudeSessionTarget0911Tests(SubswitchdTestCase):
    @staticmethod
    def _initialized(home):
        Path(home, ".claude.json").write_text(
            '{"hasCompletedOnboarding":true}', encoding="utf-8"
        )
        transcript = Path(home, "projects", "fixture", UUID + ".jsonl")
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text('{"type":"summary"}\n', encoding="utf-8")

    def _account(self, slot, fable, healthy=True):
        return self.d.AccountEvaluation(
            str(slot), healthy, 0.1 if healthy else None,
            fable, not healthy, five_hour_percent=10.0,
            fable_percent=fable,
        )

    def _snapshot(self, observed_at=NOW - 5, probe_at=NOW - 5, fable=12.0):
        return self.d.ProviderSnapshot("claude", "1", (
            self.d.AccountSnapshot(
                "1", (
                    self.d.Window("scoped:Fable", fable, self.d.WindowKind.WEEKLY, RESET),
                ), observed_at=observed_at, probe_succeeded_at=probe_at,
                valid_observation=True, credential_usable=True,
            ),
        ))

    def _run(self, *, persisted=True, observed_at=NOW - 5, probe_at=NOW - 5,
             fable=12.0, error=None):
        sales = Path(self.tempdir.name) / ".claude-6"
        admin = Path(self.tempdir.name) / ".claude-4"
        sales.mkdir(exist_ok=True)
        admin.mkdir(exist_ok=True)
        self._initialized(sales)
        self._initialized(admin)
        selection = self._snapshot()
        landing = self._snapshot(observed_at, probe_at, fable)
        if error:
            landing = self.d.ProviderSnapshot("claude", "1", (
                self.d.AccountSnapshot(
                    "1", landing.accounts[0].windows, observed_at=observed_at,
                    probe_succeeded_at=probe_at, error=error,
                    valid_observation=True, credential_usable=True,
                ),
            ))
        state = self.d.default_state()
        # The independent Forge choice is allowed only when the authenticated
        # profile and physical-home binding agree on the actual account.
        state["claudeLaneBindings"] = {
            str(admin): {"digest": "a" * 64, "accessTokenDigest": "d" * 64},
            str(sales): {"digest": "b" * 64, "accessTokenDigest": "e" * 64},
        }
        state["claudeLaneVerifiedProfiles"] = {
            "1": {"digest": "a" * 64, "accessTokenDigest": "d" * 64},
            "3": {"digest": "b" * 64, "accessTokenDigest": "e" * 64},
        }
        if persisted:
            state["snapshots"]["claude"] = self.d.snapshot_json(landing)
        hit = {
            "pane": "%sales", "pid": "77", "pids": ["77"],
            "claudePid": "77", "agentPid": "77", "agentStartedAt": 1.0,
            "home": str(sales), "accountId": "3", "wallKind": "fable",
            "wallStatus": FABLE_WALL, "fingerprint": "fable-wall",
            "sessionId": UUID, "session": "Sales", "window": "sales",
            "windowId": "@3", "cwd": "/work", "screenCapture": FABLE_WALL + "\n" + "─"*40 + "\n❯\n" + "─"*40 + "\n  Fable 5.1 | ctx: 1k/1000k (1%) | main\n  ⏸ plan mode on (shift+tab to cycle) · ← for agents\n",
        }
        result = self.d.PolicyResult((), self.d.PolicyState(), (
            self._account("1", 12.0), self._account("3", 100.0, False),
        ))
        inventory = {
            "77": {
                "parent": "1", "argv": [
                    "claude", "--resume", UUID, "--model", "fable",
                    "--effort", "high", "--permission-mode", "plan",
                    "--settings", "/work/.claude/settings.json",
                ], "executable": "claude", "start_time": 1.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + str(sales)],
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
                [hit], result,
                {"homes": [str(admin), str(Path(self.tempdir.name) / ".unused"), str(sales)],
                 "fableReserveFloorPct": 20,
                 "watcher": {"autoResume": True, "resumeMode": "shadow"}},
                state, NOW, True, self.log, landed_account=None,
                inventory_source=lambda: inventory, selection_snapshot=selection,
            )
        return moved, state, admin

    def test_shadow_resolves_current_authenticated_admin_for_sales_fable_wall(self):
        moved, state, admin = self._run()
        self.assertEqual(1, len(moved), self.log.path.read_text())
        log = self.log.path.read_text(encoding="utf-8")
        self.assertIn("%sales", log)
        self.assertIn(str(admin), log)
        self.assertEqual(1, state["operationalCounters"]["resume_shadow_would_act"])

    def test_fable_target_refuses_stale_429_or_missing_landing_proof_on_repeat_tick(self):
        for label, kwargs in {
            "stale": {"observed_at": NOW - 901},
            "429": {"error": "HTTP 429"},
            "missing": {"persisted": False},
        }.items():
            with self.subTest(label=label):
                moved, state, _admin = self._run(**kwargs)
                self.assertEqual([], moved)
                self.assertEqual(1, state["operationalCounters"]["resume_shadow_blocked_by_guard"])

    def test_resume_argv_preserves_explicit_execution_options_and_never_replays_prompt(self):
        argv = [
            "claude", "--resume", UUID, "--model", "fable", "--effort", "high",
            "--permission-mode", "plan", "--settings", "/work/settings.json",
        ]
        self.assertEqual(
            ["claude", "--resume", UUID, "--model", "fable", "--effort", "high",
             "--permission-mode", "plan", "--settings", "/work/settings.json"],
            self.d._linux_allocation_resume_argv((argv, "/home/fixture"), UUID),
        )
        self.assertIsNone(self.d._linux_allocation_resume_argv(
            (argv + ["original user prompt"], "/home/fixture"), UUID,
        ))
        self.assertEqual(
            ["/usr/bin/claude", "--resume", UUID, "--model", "claude-fable-5-1",
             "--effort", "high", "--permission-mode", "plan"],
            self.d._linux_allocation_resume_argv(([
                "/usr/bin/claude", "--session-id", UUID, "--model",
                "claude-fable-5-1", "--effort", "high", "--permission-mode",
                "plan", "Read marker.txt, run pwd then answer marker",
            ], "/home/fixture"), UUID, allow_trailing_prompt=True),
        )
        self.assertEqual(
            ["claude", "--settings", '{"effortLevel":"high"}', "--resume", UUID,
             "--permission-mode", "plan", "--model", "fable"],
            self.d._linux_allocation_resume_argv(
                (["claude", "--resume", UUID, "--permission-mode", "plan"], "/home/fixture"),
                UUID, "fable",
            ),
        )
        self.assertIsNone(self.d._linux_allocation_resume_argv(
            (["claude", "--resume", UUID, "--unknown-runtime-option"], "/home/fixture"),
            UUID, "fable",
        ))
        for argv in (
            ["claude", "unsent request"], ["claude", "--print", "hi"],
            ["claude", "--resume"], ["claude", "--resume", "different-uuid"],
            ["claude", "--continue"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNone(self.d._linux_allocation_resume_argv(
                    (argv, "/home/fixture"), UUID,
                ))
        self.assertIsNone(self.d._linux_allocation_resume_argv(
            (["claude", "--resume", "different-uuid"], "/home/fixture"),
            UUID, allow_bare_resume_picker=True,
        ))

    def test_resume_effort_default_preserves_explicit_flags_and_settings(self):
        base = ["claude", "--session-id", UUID, "--model", "claude-opus-5-5"]
        default = ["--settings", '{"effortLevel":"high"}']
        for extra, injected in (
            ([], default),
            (["--effort", "xhigh"], []),
            (["--effort=xhigh"], []),
            (["--settings", '{"effortLevel":"medium"}'], []),
            (["--settings", '{"effortLevel":"high","env":{"CLAUDE_CODE_AUTO_COMPACT_WINDOW":"300k"}}'], []),
            (["--settings", "/work/settings.json"], []),
            (["--settings=/work/settings.json"], []),
            (default, []),
        ):
            with self.subTest(extra=extra):
                self.assertEqual(
                    ["claude", *injected, "--resume", UUID, "--model",
                     "claude-opus-5-5", *extra],
                    self.d._linux_allocation_resume_argv(
                        (base + extra, "/home/fixture"), UUID),
                )

    def test_independent_target_requires_distinct_current_identity_and_skips_stale_peer(self):
        homes = [Path(self.tempdir.name) / name for name in ("admin", "peer", "sales")]
        for home in homes:
            home.mkdir(exist_ok=True)
            self._initialized(home)
        accounts = tuple(
            self.d.AccountSnapshot(
                str(slot), (self.d.Window("scoped:Fable", 12.0, self.d.WindowKind.WEEKLY, RESET),),
                observed_at=NOW - 5, probe_succeeded_at=NOW - 5,
                valid_observation=True, credential_usable=True,
            ) for slot in ("1", "2", "3")
        )
        selection = self.d.ProviderSnapshot("claude", "1", accounts)
        result = self.d.PolicyResult((), self.d.PolicyState(), (
            self._account("1", 12.0), self._account("2", 12.0),
            self._account("3", 100.0, False),
        ))
        state = self.d.default_state()
        state["claudeLaneBindings"] = {
            str(homes[0]): {"digest": "a" * 64, "accessTokenDigest": "d" * 64},
            str(homes[1]): {"digest": "b" * 64, "accessTokenDigest": "e" * 64},
            str(homes[2]): {"digest": "c" * 64, "accessTokenDigest": "f" * 64},
        }
        state["claudeLaneVerifiedProfiles"] = {
            "1": {"digest": "a" * 64, "accessTokenDigest": "d" * 64},
            "2": {"digest": "b" * 64, "accessTokenDigest": "e" * 64},
            "3": {"digest": "c" * 64, "accessTokenDigest": "f" * 64},
        }
        state["snapshots"]["claude"] = self.d.snapshot_json(selection)
        hit = {"home": str(homes[2]), "accountId": "3", "accountDigest": "c" * 64,
               "wallKind": "fable", "sessionId": UUID}
        config = {"homes": [str(home) for home in homes], "fableReserveFloorPct": 20}
        self.assertEqual("1", self.d._independent_claude_resume_target(
            result, config, hit, selection, state, NOW).account_id)

        # A healthy first peer with different permissions must not starve a
        # compatible lower-ranked home. Neither file is changed by selection.
        settings = homes[0] / "settings.json"
        settings.write_text('{"permissions":{"deny":["Bash"]}}')
        self.assertEqual("2", self.d._independent_claude_resume_target(
            result, config, hit, selection, state, NOW).account_id)
        self.assertEqual('{"permissions":{"deny":["Bash"]}}', settings.read_text())
        settings.unlink()  # This test created the temporary fixture.

        # A different home carrying the same authenticated account is not a
        # recovery target.  The next truly distinct fresh peer is considered.
        state["claudeLaneBindings"][str(homes[0])]["digest"] = "c" * 64
        state["claudeLaneVerifiedProfiles"]["1"].update(digest="c" * 64)
        self.assertEqual("2", self.d._independent_claude_resume_target(
            result, config, hit, selection, state, NOW).account_id)

        # An identity-less first peer cannot be selected either.
        state["claudeLaneBindings"][str(homes[0])]["digest"] = "a" * 64
        state["claudeLaneVerifiedProfiles"].pop("1")
        self.assertEqual("2", self.d._independent_claude_resume_target(
            result, config, hit, selection, state, NOW).account_id)

        # Latest persisted 429/stale evidence disqualifies Admin without
        # abandoning the fresh peer in the same ranking pass.
        state["claudeLaneVerifiedProfiles"]["1"] = {
            "digest": "a" * 64, "accessTokenDigest": "d" * 64,
        }
        stale_admin = self.d.AccountSnapshot(
            "1", accounts[0].windows, observed_at=NOW - 901,
            probe_succeeded_at=NOW - 901, valid_observation=True,
            credential_usable=True, error="HTTP 429",
        )
        state["snapshots"]["claude"] = self.d.snapshot_json(
            self.d.ProviderSnapshot("claude", "1", (stale_admin, accounts[1], accounts[2]))
        )
        self.assertEqual("2", self.d._independent_claude_resume_target(
            result, config, hit, selection, state, NOW).account_id)

    def test_enforce_enters_real_resume_path_with_prompt_stripped(self):
        self._assert_enforce_replay()

    def test_dead_walled_pane_uses_exited_source_recovery_path(self):
        self._assert_enforce_replay(dead_pane=True)

    def test_allocation_keeps_current_plan_mode_over_stale_bypass(self):
        self._assert_enforce_replay(allocation=True)

    def _assert_enforce_replay(self, allocation=False, dead_pane=False):
        sales = Path(self.tempdir.name) / ".claude-6"; sales.mkdir(exist_ok=True)
        admin = Path(self.tempdir.name) / ".claude-4"; admin.mkdir(exist_ok=True)
        self._initialized(sales)
        self._initialized(admin)
        state = self.d.default_state()
        hit = {
            "pane": "%sales", "pid": "77", "pids": ["77"], "claudePid": "77",
            "agentPid": "77", "agentStartedAt": 1.0, "home": str(sales),
            "accountId": "3", "wallKind": "fable", "wallStatus": FABLE_WALL,
            "fingerprint": "enforce-prompt", "sessionId": UUID, "session": "Sales",
            "paneDead": dead_pane,
            "window": "sales", "windowId": "@3", "cwd": "/work",
            "screenCapture": FABLE_WALL + "\n" + "─"*40 + "\n❯\n" + "─"*40 + "\n  Fable 5.1 | ctx: 1k/1000k (1%) | main\n  ⏸ plan mode on (shift+tab to cycle) · ← for agents\n",
        }
        selection = self._snapshot()
        state["snapshots"]["claude"] = self.d.snapshot_json(selection)
        result = self.d.PolicyResult((), self.d.PolicyState(), (
            self._account("1", 12.0), self._account("3", 100.0, False),
        ))
        inventory = {"77": {"argv": [
            "/usr/bin/claude", "--session-id", UUID, "--model", "claude-fable-5-1",
            "--effort", "high",
        ] + (["--dangerously-skip-permissions"] if allocation else [
            "--permission-mode", "plan", "Read marker.txt, run pwd then answer marker",
        ]), "executable": "/usr/bin/claude", "environment": ["CLAUDE_CONFIG_DIR=" + str(sales)],
            "open_paths": ["/tmp/%s.jsonl" % UUID]}}
        authorization = Mock(authorized=True)
        with patch.object(self.d, "reconcile_claude_replacement_reservations"), \
             patch.object(self.d, "claude_resume_uuid", return_value=("argv", UUID)), \
             patch.object(self.d, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(self.d, "_fresh_claude_resume_authorized", return_value=True), \
             patch.object(self.d, "_claude_history_transfer_preflight", return_value=dead_pane), \
             patch.object(self.d, "_start_claude_inplace_move") as inplace_move, \
             patch.object(self.d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(self.d, "_resolve_claude_replacement", return_value=self.d.Resolved("absent")), \
             patch.object(self.d, "_run_authorized_claude_action", return_value=((1, "", "fixture refusal"), authorization)) as action, \
             patch.object(self.d, "run_command", return_value=(0, "❯\n", "")):
            moved = self.d.resume_claude_panes(
                [hit], result, {"homes": [str(admin), str(Path(self.tempdir.name) / ".unused"), str(sales)],
                                "fableReserveFloorPct": 20, "_allocationMigration": allocation,
                                "watcher": {"autoResume": True, "resumeMode": "enforce"}},
                state, NOW, True, self.log, landed_account="1",
                inventory_source=lambda: inventory, selection_snapshot=selection,
            )
        self.assertEqual([], moved)
        inplace_move.assert_not_called()
        self.assertIsNotNone(action.call_args, repr(state))
        create = action.call_args.args[0]
        self.assertEqual("new-window", create[1])
        self.assertIn("--resume " + UUID, create[-1])
        self.assertIn("--model claude-fable-5-1", create[-1])
        self.assertIn("--permission-mode plan", create[-1])
        self.assertNotIn("Read marker.txt", create[-1])
        self.assertNotIn("--dangerously-skip-permissions", create[-1])
        self.assertIn("/work", create)

    def test_multiple_hits_select_independently_in_one_shadow_tick(self):
        homes = [Path(self.tempdir.name) / name for name in ("admin", "peer", "sales")]
        for home in homes:
            home.mkdir(exist_ok=True)
            self._initialized(home)
        accounts = tuple(
            self.d.AccountSnapshot(
                str(slot), (self.d.Window("scoped:Fable", used, self.d.WindowKind.WEEKLY, RESET),),
                observed_at=NOW - 5, probe_succeeded_at=NOW - 5,
                valid_observation=True, credential_usable=True,
            ) for slot, used in (("1", 12.0), ("2", 12.0), ("3", 100.0))
        )
        selection = self.d.ProviderSnapshot("claude", "1", accounts)
        result = self.d.PolicyResult((), self.d.PolicyState(), (
            self._account("1", 12.0), self._account("2", 12.0),
            self._account("3", 100.0, False),
        ))
        state = self.d.default_state()
        state["snapshots"]["claude"] = self.d.snapshot_json(selection)
        state["claudeLaneBindings"] = {
            str(home): {"digest": digest * 64, "accessTokenDigest": token * 64}
            for home, digest, token in zip(homes, "abc", "def")
        }
        state["claudeLaneVerifiedProfiles"] = {
            str(slot): {"digest": digest * 64, "accessTokenDigest": token * 64}
            for slot, digest, token in zip((1, 2, 3), "abc", "def")
        }
        hit_template = {
            "pid": "77", "pids": ["77"], "claudePid": "77", "agentPid": "77",
            "agentStartedAt": 1.0, "wallKind": "fable", "wallStatus": FABLE_WALL,
            "session": "work", "window": "work", "windowId": "@1", "cwd": "/work",
            "screenCapture": FABLE_WALL + "\n" + "─"*40 + "\n❯\n" + "─"*40 + "\n  Fable 5.1 | ctx: 1k/1000k (1%) | main\n  ⏸ plan mode on (shift+tab to cycle) · ← for agents\n",
        }
        first = dict(hit_template, pane="%sales", home=str(homes[2]), accountId="3",
                     accountDigest="c" * 64, fingerprint="sales-wall", sessionId=UUID)
        second_uuid = "123e4567-e89b-12d3-a456-426614174001"
        for home in homes:
            Path(home, "projects", "fixture", second_uuid + ".jsonl").write_text(
                '{"type":"summary"}\n', encoding="utf-8"
            )
        second = dict(hit_template, pane="%admin", home=str(homes[0]), accountId="1",
                      accountDigest="a" * 64, fingerprint="admin-wall", sessionId=second_uuid,
                      pid="78", pids=["78"], claudePid="78", agentPid="78")
        inventory = {
            "77": {"argv": ["claude", "--resume", UUID, "--model", "claude-fable-5-1",
                            "--permission-mode", "plan"], "executable": "claude",
                   "environment": ["CLAUDE_CONFIG_DIR=" + str(homes[2])]},
            "78": {"argv": ["claude", "--resume", second_uuid, "--model", "claude-fable-5-1",
                            "--permission-mode", "plan"], "executable": "claude",
                   "environment": ["CLAUDE_CONFIG_DIR=" + str(homes[0])]},
        }
        with patch.object(self.d, "reconcile_claude_replacement_reservations"), \
             patch.object(self.d, "claude_resume_uuid", side_effect=[("argv", UUID), ("argv", second_uuid)]), \
             patch.object(self.d, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(self.d, "_fresh_claude_resume_authorized", return_value=True), \
             patch.object(self.d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(self.d, "run_command", return_value=(0, "", "")):
            moved = self.d.resume_claude_panes(
                [first, second], result,
                {"homes": [str(home) for home in homes], "fableReserveFloorPct": 20,
                 "watcher": {"autoResume": True, "resumeMode": "shadow"}},
                state, NOW, True, self.log, landed_account=None,
                inventory_source=lambda: inventory, selection_snapshot=selection,
            )
        self.assertEqual(2, len(moved))
        log = self.log.path.read_text(encoding="utf-8")
        self.assertIn(str(homes[0]), log)  # Sales -> current Admin.
        self.assertIn(str(homes[1]), log)  # Admin -> fresh peer, not prior target.
