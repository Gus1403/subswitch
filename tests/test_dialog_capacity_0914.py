#!/usr/bin/env python3
"""Independent recovery from a current weekly-limit choice dialog."""

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase

_DEFAULT_SELECTION_SNAPSHOT = object()


class DialogCapacity0914Tests(SubswitchdTestCase):
    NOW = datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc).timestamp()
    UUID = "11111111-1111-4111-8111-111111111111"
    PANE = "%weekly-capacity"

    DIALOG = """\
  You've hit your weekly limit · resets Sep 17, 4pm (Europe/Berlin)
  What do you want to do?

  ❯ 1. Stop and wait for limit to reset
    2. Wait here, then continue automatically at Sep 17, 4pm
    3. Switch to usage credits

  Enter to confirm · Esc to cancel
"""

    def setUp(self):
        super().setUp()
        self.source = self.config_root / "source"
        self.target = self.config_root / "target"
        self.source.mkdir(parents=True)
        self.target.mkdir()
        transcript = self.target / "projects" / "fixture" / (self.UUID + ".jsonl")
        transcript.parent.mkdir(parents=True)
        transcript.write_text('{"type":"summary"}\n', encoding="utf-8")
        source_transcript = self.source / "projects" / "fixture" / (self.UUID + ".jsonl")
        source_transcript.parent.mkdir(parents=True, exist_ok=True)
        source_transcript.write_bytes(transcript.read_bytes())
        self.inventory = {
            "77": {
                "argv": ["claude", "--resume", self.UUID],
                "executable": "claude",
                "environment": ["CLAUDE_CONFIG_DIR=" + str(self.source)],
                "parent": "1", "start_time": 123.0,
            },
        }

    def _candidate(self):
        wall = self.daemon._claude_usage_limit_dialog_match(self.DIALOG)
        return {
            "pane": self.PANE, "pid": "77", "claudePid": "77",
            "agentPid": "77", "agentStartedAt": 123.0,
            "home": str(self.source), "pids": ["77"],
            "session": "weekly-capacity", "window": "weekly-capacity",
            "windowId": "@77", "sessionId": self.UUID,
            "sessionIdSource": "argv", "accountId": "1",
            "accountDigest": "source-digest", "wallKind": wall.kind,
            "wallStatus": wall.banner, "screenCapture": self.DIALOG,
            "dialogOptions": self.daemon.claude_usage_limit_dialog_options(self.DIALOG),
            "captureDigest": self.daemon.hashlib.sha256(
                self.DIALOG.encode("utf-8")
            ).hexdigest(),
            "fingerprint": self.daemon.claude_limit_fingerprint(
                self.DIALOG, 400, self.NOW,
            ),
            "resumeInventory": self.inventory,
        }

    def _reserve(self, candidate, *, result=object(),
                 snapshot=_DEFAULT_SELECTION_SNAPSHOT, resume_mode="enforce"):
        state = self.daemon.default_state()
        if snapshot is _DEFAULT_SELECTION_SNAPSHOT:
            snapshot = self.daemon.ProviderSnapshot("claude", "1", ())
        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        config = {"claude": {"homes": [str(self.source), str(self.target)],
                             "_resumeMode": resume_mode},
                  "watcher": {"nudgeMode": "enforce", "resumeMode": resume_mode},
                  "enforce": True}
        self.daemon.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(self.daemon.CONFIG_PATH, json.dumps(config) + "\n")
        lock = self.daemon.acquire_control_lock()
        try:
            return state, self.daemon._reserve_expired_claude_nudges(
                [candidate],
                config,
                state, self.NOW, True, self.log, lock,
                inventory_source=lambda: self.inventory,
                resume_result=result, selection_snapshot=snapshot,
            )
        finally:
            self.daemon.release_control_lock(lock)

    def test_safe_independent_target_stops_once_then_leaves_exact_uuid_for_recovery(self):
        candidate = self._candidate()
        target = SimpleNamespace(account_id="2")
        with patch.object(
            self.daemon, "_independent_claude_resume_target", return_value=target,
        ) as picker:
            state, intents = self._reserve(candidate)

        self.assertEqual(1, picker.call_count)
        self.assertEqual([str(self.source), str(self.target)],
                         picker.call_args.args[1].get("homes"))
        self.assertEqual(1, len(intents))
        intent = intents[0]
        self.assertEqual("1", intent["text"])
        self.assertEqual("2", intent["dialogIndependentResumeTarget"])
        self.assertFalse(intent["dialogFollowupNudge"])
        self.assertEqual(self.UUID, intent["sessionId"])

        commands = []
        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            if arguments[:2] == ["tmux", "display-message"]:
                return 0, "%s\t77\tclaude\t400\t0\n" % self.PANE, ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, self.DIALOG, ""
            if arguments[:2] == ["tmux", "send-keys"]:
                return 0, "", ""
            raise AssertionError(arguments)

        with patch.object(
                self.daemon, "_independent_claude_resume_target",
                return_value=target,
        ), patch.object(self.daemon, "run_command", side_effect=command):
            acted = self.daemon.execute_reserved_claude_nudges(
                intents, state, self.NOW, self.log,
                inventory_source=lambda: self.inventory,
            )

        sends = [item for item in commands if item[:2] == ["tmux", "send-keys"]]
        self.assertEqual([self.PANE], acted)
        self.assertEqual([
            ["tmux", "send-keys", "-t", self.PANE, "-l", "1"],
            ["tmux", "send-keys", "-t", self.PANE, "Enter"],
        ], sends)
        self.assertNotIn(self.daemon.DEFAULT_CLAUDE_NUDGE_TEXT, str(sends))

        # Stop exposes the unchanged session to the normal next-tick recovery
        # path. It independently selects again; this dialog intent itself is
        # not a durable authorization for account 2.
        recovery_hit = dict(candidate, wallStatus="", screenCapture="")
        result = self.daemon.PolicyResult((), self.daemon.PolicyState(), ())
        with patch.object(self.daemon, "reconcile_claude_replacement_reservations"), \
                patch.object(self.daemon, "_independent_claude_resume_target", return_value=target) as recovery_picker, \
                patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", self.UUID)), \
                patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
                patch.object(self.daemon, "_fresh_claude_resume_authorized", return_value=True), \
                patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]), \
                patch.object(self.daemon, "_claude_recovery_argv", return_value=["claude", "--resume", self.UUID]):
            moved = self.daemon.resume_claude_panes(
                [recovery_hit], result,
                {"homes": [str(self.source), str(self.target)],
                 "watcher": {"autoResume": True, "resumeMode": "shadow"}},
                state, self.NOW + 1, True, self.log,
                inventory_source=lambda: self.inventory,
            )
        self.assertEqual(1, recovery_picker.call_count)
        self.assertEqual([
            "%s shadow session=weekly-capacity remedy=forge-resume weekly-capacity"
            % self.PANE,
        ], moved)

    def test_shadow_recovery_keeps_wait_and_never_selects_stop(self):
        with patch.object(self.daemon, '_independent_claude_resume_target') as picker:
            _state, intents = self._reserve(self._candidate(), resume_mode='shadow')
        picker.assert_not_called()
        self.assertEqual('2', intents[0]['text'])
        self.assertFalse(intents[0]['dialogIndependentResumeTarget'])

    def test_no_target_unknown_selection_or_active_child_keeps_wait(self):
        target = SimpleNamespace(account_id="2")
        with self.subTest(label="no-target"), patch.object(
            self.daemon, "_independent_claude_resume_target", return_value=None,
        ):
            _state, intents = self._reserve(self._candidate())
            self.assertEqual("2", intents[0]["text"])

        # An absent current selection snapshot is unknown, never a carried
        # authorization from a prior probe.
        with self.subTest(label="unknown-selection"):
            _state, intents = self._reserve(
                self._candidate(), result=object(), snapshot=None,
            )
            self.assertEqual("2", intents[0]["text"])

        with self.subTest(label="active-child"), patch.object(
                self.daemon, "_independent_claude_resume_target",
                return_value=target,
        ):
            old_inventory = self.inventory
            self.inventory = {
                **self.inventory,
                "78": {"parent": "77", "argv": ["monitor"], "start_time": 124.0},
            }
            try:
                _state, intents = self._reserve(self._candidate())
            finally:
                self.inventory = old_inventory
            self.assertEqual("2", intents[0]["text"])
            self.assertFalse(intents[0]["dialogIndependentResumeTarget"])
            self.assertFalse(intents[0]["dialogFollowupNudge"])

    def test_final_dispatch_rebuilds_mode_from_persisted_global_config(self):
        d = self.daemon
        target = SimpleNamespace(account_id="2")
        with patch.object(d, "_independent_claude_resume_target", return_value=target):
            state, intents = self._reserve(self._candidate())
        config = json.loads(d.CONFIG_PATH.read_text())
        config["claude"].pop("_resumeMode")
        d.CONFIG_PATH.write_text(json.dumps(config))
        sends = []
        def command(arguments, **_kwargs):
            if arguments[:2] == ["tmux", "display-message"]:
                return 0, "%s\t77\tclaude\t400\t0\n" % self.PANE, ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, self.DIALOG, ""
            if arguments[:2] == ["tmux", "send-keys"]:
                sends.append(list(arguments))
                return 0, "", ""
            raise AssertionError(arguments)
        with patch.object(d, "_independent_claude_resume_target", return_value=target), \
                patch.object(d, "run_command", side_effect=command):
            acted = d.execute_reserved_claude_nudges(
                intents, state, self.NOW, self.log,
                inventory_source=lambda: self.inventory,
            )
        self.assertEqual([self.PANE], acted)
        self.assertEqual(2, len(sends))

    def test_config_change_during_final_source_check_prevents_stop(self):
        d = self.daemon
        target = SimpleNamespace(account_id="2")
        with patch.object(d, "_independent_claude_resume_target", return_value=target):
            state, intents = self._reserve(self._candidate())
        sends = []
        def command(arguments, **_kwargs):
            if arguments[:2] == ["tmux", "display-message"]:
                return 0, "%s\t77\tclaude\t400\t0\n" % self.PANE, ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, self.DIALOG, ""
            if arguments[:2] == ["tmux", "send-keys"]:
                sends.append(list(arguments))
                return 0, "", ""
            raise AssertionError(arguments)
        original = d._authorize_claude_action
        def observe(*args, **kwargs):
            result = original(*args, **kwargs)
            config = json.loads(d.CONFIG_PATH.read_text())
            config["watcher"]["nudgeMode"] = "shadow"
            d.CONFIG_PATH.write_text(json.dumps(config))
            return result
        with patch.object(d, "_independent_claude_resume_target", return_value=target), \
                patch.object(d, "_authorize_claude_action", side_effect=observe), \
                patch.object(d, "run_command", side_effect=command):
            acted = d.execute_reserved_claude_nudges(
                intents, state, self.NOW, self.log,
                inventory_source=lambda: self.inventory,
            )
        self.assertEqual([], acted)
        self.assertEqual([], sends)

    def test_global_enforcement_off_refuses_independent_dialog_target(self):
        d = self.daemon
        config = {"enforce": False, "watcher": {"resumeMode": "enforce"},
                  "claude": {"homes": [str(self.source), str(self.target)],
                             "_resumeMode": "enforce"}}
        with patch.object(d, "_independent_claude_resume_target") as picker:
            actual = d._claude_dialog_independent_resume_target(
                self._candidate(), object(), config,
                d.ProviderSnapshot("claude", "1", ()), d.default_state(),
                self.NOW, self.log, lambda: self.inventory,
            )
        self.assertIsNone(actual)
        picker.assert_not_called()

    def test_dialog_uses_live_uuid_to_choose_shared_store_home(self):
        d = self.daemon
        candidate = self._candidate()
        candidate["sessionId"] = ""
        separate = self.config_root / "separate"
        separate.mkdir()
        (separate / ".claude.json").write_text(
            '{"hasCompletedOnboarding":true}', encoding="utf-8",
        )
        (self.target / ".claude.json").write_text(
            '{"hasCompletedOnboarding":true}', encoding="utf-8",
        )
        shutil.rmtree(self.target / "projects")
        source_transcript = self.source / "projects" / "fixture" / (self.UUID + ".jsonl")
        source_transcript.parent.mkdir(parents=True, exist_ok=True)
        source_transcript.write_text('{"type":"summary"}\n', encoding="utf-8")
        (self.target / "projects").symlink_to(self.source / "projects")
        config = {
            "claude": {"homes": [str(self.source), str(separate), str(self.target)]},
            "watcher": {"resumeMode": "enforce"}, "enforce": True,
        }
        result = d.PolicyResult((), d.PolicyState(), tuple(
            d.AccountEvaluation(str(index), True, 0.1, 10.0, False,
                                five_hour_percent=10.0)
            for index in range(1, 4)
        ))
        snapshot = d.ProviderSnapshot("claude", "1", tuple(
            d.AccountSnapshot(str(index), observed_at=self.NOW)
            for index in range(1, 4)
        ))
        readiness = SimpleNamespace(**{name: True for name in (
            "home_uuid_ready", "pane_alive", "expected_wall_current",
            "spinner_absent", "no_direct_children", "pane_pid_pinned",
            "agent_pid_pinned", "agent_start_pinned",
        )}, background_pending=False)
        with patch.object(d, "_claude_resume_peer_identity", return_value=True), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_landing_fable_headroom", return_value=(True, "ok", 90.0)), \
             patch.object(d, "_claude_resume_readiness", return_value=readiness):
            target = d._claude_dialog_independent_resume_target(
                candidate, result, config, snapshot, d.default_state(),
                self.NOW, self.log, lambda: self.inventory,
            )
        self.assertIsNotNone(target)
        self.assertEqual("3", target.account_id)
        self.assertEqual(self.UUID, candidate["sessionId"])

    def test_dispatch_uses_latest_persisted_quota_before_each_stop_key(self):
        d = self.daemon
        target = SimpleNamespace(account_id="2")
        original = d.ProviderSnapshot("claude", "1", (
            d.AccountSnapshot("2", (d.Window("weekly", 0.0, d.WindowKind.WEEKLY),),
                              observed_at=self.NOW, credential_usable=True),
        ))
        for stage in ("before-text", "before-enter"):
            with self.subTest(stage=stage):
                with patch.object(d, "_independent_claude_resume_target", return_value=target):
                    state, intents = self._reserve(self._candidate(), snapshot=original)
                def write_quota(used):
                    disk = json.loads(d.STATE_PATH.read_text())
                    disk.setdefault("snapshots", {})["claude"] = {
                        "active_account_id": "1", "accounts": [{
                            "account_id": "2", "observed_at": self.NOW,
                            "credential_usable": True,
                            "windows": [{"name": "weekly", "kind": "weekly",
                                         "used_percent": used}],
                        }],
                    }
                    d.STATE_PATH.write_text(json.dumps(disk))
                write_quota(100.0 if stage == "before-text" else 0.0)
                sends = []
                def command(arguments, **_kwargs):
                    if arguments[:2] == ["tmux", "display-message"]:
                        return 0, "%s\t77\tclaude\t400\t0\n" % self.PANE, ""
                    if arguments[:2] == ["tmux", "capture-pane"]:
                        return 0, self.DIALOG, ""
                    if arguments[:2] == ["tmux", "send-keys"]:
                        sends.append(list(arguments))
                        if stage == "before-enter":
                            write_quota(100.0)
                        return 0, "", ""
                    raise AssertionError(arguments)
                def choose(_candidate, _result, _config, snapshot, *_args):
                    return target if snapshot.accounts[0].windows[0].used_percent < 100 else None
                with patch.object(d, "_independent_claude_resume_target", side_effect=choose), \
                        patch.object(d, "run_command", side_effect=command):
                    acted = d.execute_reserved_claude_nudges(
                        intents, state, self.NOW, self.log,
                        inventory_source=lambda: self.inventory,
                    )
                self.assertEqual([], acted)
                self.assertEqual(0 if stage == "before-text" else 1, len(sends))
                self.assertFalse(any(call[-1] == "Enter" for call in sends))

    def test_stop_is_not_sent_when_current_target_is_exhausted_after_reservation(self):
        target = SimpleNamespace(account_id="2")
        with patch.object(
                self.daemon, "_independent_claude_resume_target", return_value=target,
        ):
            state, intents = self._reserve(self._candidate())

        commands = []
        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            if arguments[:2] == ["tmux", "display-message"]:
                return 0, "%s\t77\tclaude\t400\t0\n" % self.PANE, ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, self.DIALOG, ""
            raise AssertionError(arguments)

        # A recovery that consumes the peer before final dispatch leaves no
        # eligible target.  The stale Stop choice must remain untouched.
        with patch.object(
                self.daemon, "_independent_claude_resume_target",
                return_value=None,
        ) as picker, patch.object(self.daemon, "run_command", side_effect=command):
            acted = self.daemon.execute_reserved_claude_nudges(
                intents, state, self.NOW, self.log,
                inventory_source=lambda: self.inventory,
            )

        self.assertEqual([], acted)
        self.assertEqual(1, picker.call_count)
        self.assertFalse(any(item[:2] == ["tmux", "send-keys"] for item in commands))

    def test_stop_enter_is_not_sent_when_current_target_identity_drifts(self):
        target = SimpleNamespace(account_id="2")
        with patch.object(
                self.daemon, "_independent_claude_resume_target", return_value=target,
        ):
            state, intents = self._reserve(self._candidate())

        commands = []
        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            if arguments[:2] == ["tmux", "display-message"]:
                return 0, "%s\t77\tclaude\t400\t0\n" % self.PANE, ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, self.DIALOG, ""
            if arguments[:2] == ["tmux", "send-keys"]:
                return 0, "", ""
            raise AssertionError(arguments)

        # The source remains current after Stop text, but the independently
        # authenticated peer identity changes before Enter.
        with patch.object(
                self.daemon, "_independent_claude_resume_target",
                side_effect=[target, target, None],
        ) as picker, patch.object(self.daemon, "run_command", side_effect=command):
            acted = self.daemon.execute_reserved_claude_nudges(
                intents, state, self.NOW, self.log,
                inventory_source=lambda: self.inventory,
            )

        sends = [item for item in commands if item[:2] == ["tmux", "send-keys"]]
        self.assertEqual([], acted)
        self.assertEqual(3, picker.call_count)
        self.assertEqual([["tmux", "send-keys", "-t", self.PANE, "-l", "1"]], sends)

    def test_stop_is_not_sent_when_enforcement_changes_after_reservation(self):
        target = SimpleNamespace(account_id="2")
        with patch.object(
                self.daemon, "_independent_claude_resume_target", return_value=target,
        ):
            state, intents = self._reserve(self._candidate())
        self.daemon.atomic_write(
            self.daemon.CONFIG_PATH,
            json.dumps({"claude": {"homes": [str(self.source), str(self.target)],
                                    "_resumeMode": "shadow"}}) + "\n",
        )

        commands = []
        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            if arguments[:2] == ["tmux", "display-message"]:
                return 0, "%s\t77\tclaude\t400\t0\n" % self.PANE, ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, self.DIALOG, ""
            raise AssertionError(arguments)

        with patch.object(
                self.daemon, "_independent_claude_resume_target",
        ) as picker, patch.object(self.daemon, "run_command", side_effect=command):
            acted = self.daemon.execute_reserved_claude_nudges(
                intents, state, self.NOW, self.log,
                inventory_source=lambda: self.inventory,
            )

        self.assertEqual([], acted)
        picker.assert_not_called()
        self.assertFalse(any(item[:2] == ["tmux", "send-keys"] for item in commands))


if __name__ == "__main__":
    import unittest
    unittest.main()
