"""Independent r24 review regressions at the pane and guarded move boundaries."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd as d
from tests.replay.test_episodes import QUIET_PROMPT, BANNER
from tests.test_subswitchd_unit import FakeSchedulerClock, SubswitchdTestCase

NOW = 1_800_000_000.0
UUID = "123e4567-b68c-4ce8-803c-1ce8a1cf4809"
LOGIN = "● Login expired · Please run /login\n" + QUIET_PROMPT


class R24bCoverage(unittest.TestCase):
    def setUp(self):
        self.source, self.peer = "/synthetic/source", "/synthetic/peer"
        self.state = d.default_state()
        self.config = {"homes": [self.source, self.peer]}
        self.log = Mock()
        self.snapshot = d.ProviderSnapshot("claude", "", tuple())
        self.entry = {"pane": "%1", "home": self.source, "agentPid": "77",
                      "sessionId": UUID, "session": "program", "model": "claude-opus-5-5",
                      "screenCapture": QUIET_PROMPT, "quietPrompt": True,
                      "resumeInventory": {"77": {"sessionRecord": {"pid": 77,
                                                                 "status": "idle"}}}}

    def decide(self, entry=None, *, source_usable=True, source_managed=True,
               owners=None, source_used=20, peer_used=20):
        entry = entry or self.entry
        config = dict(self.config, homes=[self.source, self.peer] if source_managed
                      else [self.peer])
        def account(_state, _snapshot, _config, home, *_args):
            return d.ClaudeAccountState(source_usable if home == self.source else True,
                NOW + 7200 if home == self.source and not source_usable else None,
                "account", "fixture")
        def windows(_snapshot, _config, home, _now):
            return {"sevenday": d.Window("sevenday",
                source_used if home == self.source else peer_used,
                d.WindowKind.WEEKLY, NOW + 7200)}
        with patch.object(d, "resolve_claude_homes", return_value=config["homes"]), \
             patch.object(d, "_lifecycle_active_owners", return_value=owners), \
             patch.object(d, "claude_account_state", side_effect=account), \
             patch.object(d, "_claude_fresh_slot_windows", side_effect=windows), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_target_reserved", return_value=False):
            return d._one_decision_shadow([entry], self.snapshot, config,
                                          self.state, NOW)["%1"]

    def test_open_refresh_incident_evacuates_source_and_excludes_target(self):
        self.state["incidents"][d.incident_id("claude", self.source,
                                                "token-refresh-login")] = {"status": "open"}
        decision = self.decide(owners=set())
        self.assertEqual(("move", "idle", self.peer),
                         (decision.action, decision.kind, decision.target_home))
        self.state["incidents"][d.incident_id("claude", self.peer,
                                                "token-refresh-login")] = {"status": "open"}
        decision = self.decide(owners=set())
        self.assertEqual(("stay", "no-target"), (decision.action, decision.reason))

    def test_target_login_dying_after_decision_refuses_dispatch(self):
        decision = self.decide(source_usable=False, owners=set())
        self.assertEqual("move", decision.action)
        self.state["incidents"][d.incident_id("claude", self.peer,
                                                "token-refresh-login")] = {"status": "open"}
        with patch.object(d, "_start_claude_inplace_move") as start, \
             patch.object(d, "_claude_target_reserved", return_value=False), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "claude_account_state", return_value=d.ClaudeAccountState(
                 True, None, "account", "stale-provider-read")):
            moved = d._execute_one_decision_moves([self.entry], {"%1": decision},
                self.config, self.snapshot, self.state, NOW, self.log, lambda: {},
                d.time.monotonic())
        self.assertEqual([], moved)
        start.assert_not_called()

    def test_customer_home_evacuation_requires_own_dead_screen(self):
        for prefix in ("customer-", "lead-", "customers-"):
            for managed, login in ((True, True), (False, False)):
                with self.subTest(prefix=prefix, managed=managed):
                    entry = dict(self.entry, session=prefix + "one")
                    if login:
                        self.state["incidents"][d.incident_id(
                            "claude", self.source, "token-refresh-login")] = {"status": "open"}
                    else:
                        self.state["incidents"].clear()
                    # An unreadable registry still owns this customer.
                    idle = self.decide(entry, source_managed=managed, owners=None)
                    self.assertEqual(("stay", "lifecycle-owned"),
                                     (idle.action, idle.reason))
                    entry["screenCapture"] = LOGIN if login else BANNER + QUIET_PROMPT
                    visible = self.decide(entry, source_managed=managed, owners=None)
                    self.assertEqual(("move", self.peer),
                                     (visible.action, visible.target_home))

    def test_login_expired_is_bare_prompt_without_draft(self):
        self.state["incidents"][d.incident_id("claude", self.source,
                                                "token-refresh-login")] = {"status": "open"}
        entry = dict(self.entry, screenCapture=LOGIN)
        decision = self.decide(entry, owners=set())
        self.assertEqual(("move", "stuck"), (decision.action, decision.kind))

    def test_unreadable_registry_keeps_customer_lifecycle_ownership(self):
        entry = dict(self.entry, session="customers-one")
        decision = self.decide(entry, owners=None)
        self.assertEqual(("stay", "lifecycle-owned"),
                         (decision.action, decision.reason))

    def test_prewall_never_moves_customer_name_even_with_readable_registry(self):
        self.state["claudeLaneBindings"] = {
            self.source: {"digest": "a" * 64}, self.peer: {"digest": "b" * 64}}
        entry = dict(self.entry, session="customer-a")
        customer = self.decide(entry, owners=set(), source_used=97)
        ordinary = self.decide(dict(entry, session="program"),
                               owners=set(), source_used=97)
        self.assertEqual("stay", customer.action)
        self.assertEqual(("move", "prewall"), (ordinary.action, ordinary.reason))

    def test_idle_refusal_keeps_open_wall_reason(self):
        pane = self.state["claudePanes"].setdefault("%1", {})
        pane["resumeDeferredReason"] = "wall-target-unavailable"
        d._claude_wall_move_refusal(self.state, self.log, "%1", UUID,
                                    "source-argv-unrecoverable", rebalance=True)
        self.assertEqual("wall-target-unavailable", pane["resumeDeferredReason"])
        self.assertEqual("source-argv-unrecoverable", pane["rebalanceDeferredReason"])

    def test_prior_idle_reservation_does_not_spend_wall_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            previous = d.default_state()
            previous["claudeReplacementReservations"]["idle"] = {
                "kind": "pane", "originalPaneId": "%1", "sessionId": UUID,
                "targetHome": self.peer, "status": "inplace-refused",
                "reservedAt": NOW - 30, "rebalance": True}
            d.atomic_write(path, d.json.dumps(previous))
            with patch.object(d, "STATE_PATH", path), \
                 patch.object(d, "acquire_control_lock", return_value=object()), \
                 patch.object(d, "release_control_lock"), \
                 patch.object(d, "_resume_attempt_allowed", return_value=(True, "ok")):
                claim, reason = d._claim_claude_resume(
                    previous, "%1", UUID, "new-wall", "pane", "program", "main", NOW,
                    original=self.entry, urgent_wall=True, urgent_target=self.peer)
        self.assertIsNotNone(claim, reason)


class WholeTickDispatch(SubswitchdTestCase):
    def run_scenario(self, *, wrapped=False, dry_run=False, subject="",
                     peer_known=True, broad_scan=False):
        root = Path(self.tempdir.name)
        source, peer = root / "source", root / "peer"
        source.mkdir(exist_ok=True); peer.mkdir(exist_ok=True)
        wrapper = root / "forge-wrapper"
        wrapper.write_text("#!/bin/sh\n")
        uuids = [UUID, "123e4567-6f73-4c3f-8000-ea174bc531ca"]
        inventory = {}
        rows = []
        for index, session_id in enumerate(uuids, 1):
            transcript = source / "projects" / "work" / (session_id + ".jsonl")
            transcript.parent.mkdir(parents=True, exist_ok=True)
            transcript.write_text("{}\n")
            pane_pid = str(70 + index) if wrapped else str(76 + index)
            agent_pid = str(76 + index)
            if wrapped:
                inventory[pane_pid] = {"parent": "1", "argv": ["bash", str(wrapper)],
                                       "environment": [], "cwd": str(root)}
            inventory[agent_pid] = {
                "parent": pane_pid if wrapped else "1",
                "argv": ["claude", "--resume", session_id],
                "environment": ["CLAUDE_CONFIG_DIR=%s" % source],
                "cwd": str(root), "open_paths": [str(transcript)]}
            rows.append("%%%d\t%s\t%s\t100\tfixture\tmain\t%s\t@%d\tforge-shell forge" % (
                index, pane_pid, "bash" if wrapped else "claude", root, index))
        config = {"enforce": True, "notify": False, "alerts": {"rawClaudeProcesses": True},
                  "dailyProof": {"enabled": False},
                  "claude": {"enabled": True, "directFallback": False,
                             "identityGuard": False, "homes": [str(source), str(peer)],
                             "watcher": {"wrapperProgram": str(wrapper)}},
                  "codex": {"enabled": False, "homes": [], "planGuard": False}}
        if subject:
            config["_resumeSubject"] = subject
        now = NOW
        snapshot = self.d.ProviderSnapshot("claude", "1", (
            self.d.AccountSnapshot("1", (self.d.Window("fiveHour", 100,
                self.d.WindowKind.FIVE_HOUR, now + 7200),), now, None,
                probe_succeeded_at=now, probe_allowed=True),
            self.d.AccountSnapshot("2", (self.d.Window("fiveHour", 10,
                self.d.WindowKind.FIVE_HOUR, now + 7200),), now, None,
                probe_succeeded_at=now, probe_allowed=True)))
        moves = []
        collect_scan = self.d.collect_claude_pane_scan
        def injected_scan(inventory_source, scan_config):
            # An upstream complete scan can include other panes. The action
            # scope must still be applied after the one-decision adapter.
            if broad_scan:
                scan_config = dict(scan_config, _resumeSubject="")
            return collect_scan(inventory_source, scan_config)
        def command(arguments, **_kwargs):
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, BANNER + QUIET_PROMPT, ""
            if arguments[:2] == ["tmux", "list-panes"]:
                return 0, "\n".join(rows) + "\n", ""
            if arguments and "forge-registry-update" in str(arguments[0]):
                return 0, "", ""
            self.fail("unexpected host command: %r" % (arguments,))
        def account(_state, _snapshot, _config, home, *_args):
            return self.d.ClaudeAccountState(
                False if home == str(source) else True if peer_known else None,
                now + 7200 if home == str(source) else None, "account", "fixture")
        def windows(_snapshot, _config, home, _now):
            if home == str(peer) and not peer_known:
                return {}
            return {"sevenday": self.d.Window("sevenday", 100 if home == str(source)
                else 10, self.d.WindowKind.WEEKLY, now + 7200)}
        with patch.object(self.d, "run_command", side_effect=command), \
             patch.object(self.d, "collect_claude_pane_scan", side_effect=injected_scan), \
             patch.object(self.d, "collect_claude", return_value=snapshot), \
             patch.object(self.d, "execute_switch", return_value=True), \
             patch.object(self.d, "claude_account_state", side_effect=account), \
             patch.object(self.d, "_claude_fresh_slot_windows", side_effect=windows), \
             patch.object(self.d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(self.d, "_claude_permission_settings_match", return_value=True), \
             patch.object(self.d, "_lifecycle_active_owners", return_value=set()), \
             patch.object(self.d, "_start_claude_inplace_move",
                          side_effect=lambda hit, *_a, **_k: moves.append(hit["pane"]) or True):
            summary = self.d.tick(config, self.d.default_state(), dry_run, self.log,
                clock=FakeSchedulerClock(now, mono=1.0),
                inventory_source=lambda: inventory)
        return moves, summary

    def test_whole_tick_dispatches_bare_and_wrapped_panes(self):
        for wrapped in (False, True):
            with self.subTest(wrapped=wrapped):
                moves, summary = self.run_scenario(wrapped=wrapped)
                self.assertEqual(["%1", "%2"], moves,
                                 self.log.path.read_text(encoding="utf-8"))
                self.assertEqual(2, len(summary.get("resumeMoved") or []))

    def test_dry_run_never_dispatches_one_decision(self):
        moves, summary = self.run_scenario(dry_run=True)
        self.assertEqual([], moves)
        self.assertEqual([], summary.get("resumeMoved") or [])

    def test_scoped_resume_dispatches_only_subject_pane(self):
        moves, summary = self.run_scenario(subject="%2", broad_scan=True)
        self.assertEqual(["%2"], moves)
        self.assertEqual(1, summary.get("resumeSubjectMatchCount"))

    def test_telemetry_backoff_does_not_follow_pointer_to_unknown_peer(self):
        moves, summary = self.run_scenario(peer_known=False)
        self.assertEqual([], moves)
        self.assertEqual([], summary.get("resumeMoved") or [])


if __name__ == "__main__":
    unittest.main()
