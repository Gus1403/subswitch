"""Frozen action trace for synthetic Claude moves across the act split."""

import copy
import hashlib
import json
from pathlib import Path
from unittest.mock import Mock, patch

from tests import test_wall_automove_0927 as wall_fixture
from tests import test_weekly_wall_moves_1110 as weekly_fixture
from tests.test_subswitchd_unit import SubswitchdTestCase

UUID = wall_fixture.UUID
capture = wall_fixture.capture
IDLE = weekly_fixture.IDLE
POST_ESC = weekly_fixture.POST_ESC
walled_source = weekly_fixture.walled_source


class MoverGolden(SubswitchdTestCase):
    # SHA-256 of the ordered tmux actions, persistence snapshots and log lines.
    # The default flag settings layer is present on each eligible relaunch.
    GOLDEN = "5caa497a258595dbade9e823fa10463b515d6c5a29c0763e0ca006d271c62cac"

    def _trace(self, scenario, source_binary="/usr/bin/claude", *, login_dead=True):
        d = self.daemon
        fixture = wall_fixture.WallAutomove0927(
            "test_current_wait_uses_owned_pane_respawn_and_customer_handoff")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        root = str(fixture.root)
        now = weekly_fixture.NOW
        state = {"claudePanes": {}, "claudeLaneBindings": {
            str(fixture.source): {"digest": "s" * 64}}}
        hit = dict(fixture.hit)
        target = str(fixture.target)
        source_model = "claude-opus-5-5"
        fallback = False
        if scenario == "dialog":
            hit["screenCapture"] = weekly_fixture.UsageDialogHidesThePermission.DIALOG
            wall = d._claude_wall_match(hit["screenCapture"])
            hit["wallStatus"], hit["wallKind"] = wall.banner, wall.kind
            state = walled_source(state, fixture.source)
            fallback = True
        elif scenario == "banner-draft":
            hit["screenCapture"] = capture().replace("❯\n", "❯ unsent draft\n")
        elif scenario == "rejected-prompt":
            hit.update(screenCapture=POST_ESC, wallStatus="", proactiveWalled=True,
                       wallPendingTurn=True, accountStateWall=True)
            state = walled_source(state, fixture.source)
        elif scenario == "idle-evacuation":
            hit.update(screenCapture=IDLE, wallStatus="", rebalance=True,
                       unmanagedEvacuation=True, loginDeadHome=login_dead)
        elif scenario == "model-switch":
            source_model = "claude-fable-5-2"
            hit.update(session="prog-example", screenCapture=IDLE.replace("Opus 5.5", "Fable 5.2"),
                       wallStatus="", proactiveWalled=True, modelSwitch=True,
                       modelOverride="claude-opus-5-5", usageWallResetAt=now + 7200)
        events = []
        reservation = {"attemptId": "a" * 32, "sessionId": UUID,
                       "originalPaneId": "%9", "fingerprint": "wall-1"}
        info = ([source_binary, "--resume", UUID, "--model", source_model,
                 "--permission-mode", "bypassPermissions"], str(fixture.source))

        def record(kind, value):
            normalized = json.dumps(value, sort_keys=True, default=str)
            events.append((kind, normalized.replace(root, "$ROOT")))

        def action(argv, _pane, _wall, kind, **_kwargs):
            record("tmux", {"kind": kind, "argv": argv})
            return (0, "", ""), Mock(reason="")

        def persist(_state, _log):
            record("state", {"reservation": copy.deepcopy(reservation),
                             "pane": copy.deepcopy(state.get("claudePanes", {}).get("%9", {}))})

        log = Mock()
        def write(message, level="INFO"):
            record("log", {"level": level, "message": message})
        log.write.side_effect = write
        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations", side_effect=persist), \
             patch.object(d, "_run_authorized_claude_action", side_effect=action), \
             patch.object(d, "_finish_claude_inplace_move", return_value=True), \
             patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(d, "_inventory_claude_process_argv", return_value=info), \
             patch.object(d, "_claude_latch_walls_capture", return_value=True), \
             patch.object(d, "_lifecycle_owns_session", return_value=False), \
             patch.object(d.time, "sleep"), \
             patch.object(d, "run_command", return_value=(0, POST_ESC, "")):
            moved = d._start_claude_inplace_move(
                hit, UUID, target, {}, state, now, log, lambda: {}, fallback=fallback)
        record("outcome", {"moved": moved, "status": reservation.get("status", "")})
        return events

    def _failed_target_trace(self):
        d = self.daemon
        events = []
        reservation = {"attemptId": "b" * 32, "sessionId": UUID,
                       "originalPaneId": "%9", "targetHome": "/synthetic/target",
                       "inplaceCwd": "/synthetic/work",
                       "inplaceCommand": "env CLAUDE_CONFIG_DIR=/synthetic/target /usr/bin/claude --resume " + UUID,
                       "inplaceFallbackCommand": "env CLAUDE_CONFIG_DIR=/synthetic/source /usr/bin/claude --resume " + UUID,
                       "inplaceSourceHit": {"pane": "%9", "home": "/synthetic/source",
                                            "sessionId": UUID}, "status": "inplace-source-exit-pending"}
        state = {}
        log = Mock()
        log.write.side_effect = lambda message, level="INFO": events.append(
            ("log", json.dumps({"level": level, "message": message}, sort_keys=True)))
        def persist(_state, _log):
            snapshot = {key: value for key, value in reservation.items() if key != "fallbackAt"}
            events.append(("state", json.dumps(snapshot, sort_keys=True)))
        def command(argv, **_kwargs):
            events.append(("tmux", json.dumps(argv)))
            return 0, "", ""
        with patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(d, "_claude_inplace_placeholder", return_value=True), \
             patch.object(d, "_load_json_object_strict", return_value={
                 "enforce": True, "watcher": {"resumeMode": "enforce"}}), \
             patch.object(d, "_claude_home_wall_latch", return_value={"wallKind": "usage"}), \
             patch.object(d, "_claude_launch_binary_ready", return_value=True), \
             patch.object(d, "_persist_claude_replacement_reservations", side_effect=persist), \
             patch.object(d, "run_command", side_effect=command), \
             patch.object(d.time, "time", return_value=1_800_000_000.0):
            finished = d._finish_claude_inplace_move(reservation, state, log, lambda: {})
        events.append(("outcome", json.dumps({"finished": finished,
                                                "status": reservation["status"]}, sort_keys=True)))
        return events

    def test_exact_mover_trace(self):
        traces = {name: self._trace(name) for name in (
            "dialog", "banner-draft", "rejected-prompt", "idle-evacuation", "model-switch")}
        traces["failed-target-fallback"] = self._failed_target_trace()
        for name, events in traces.items():
            self.assertTrue(events, name)
        digest = hashlib.sha256(json.dumps(traces, sort_keys=True,
                                           separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(self.GOLDEN, digest)

    def test_removed_versioned_source_launcher_uses_current_binary(self):
        events = self._trace("idle-evacuation", source_binary="/missing/claude/versions/old/claude")
        self.assertTrue(any(kind == "outcome" and json.loads(value)["moved"]
                            for kind, value in events))
        self.assertTrue(any(kind == "state" and "/usr/bin/claude --settings" in value
                            for kind, value in events))

    def test_evacuation_handoff_names_cause_and_customer_reread(self):
        for login_dead, cause in ((True, "its login needs a new sign-in"),
                                  (False, "it is not managed by subswitch")):
            with self.subTest(login_dead=login_dead):
                events = self._trace("idle-evacuation", login_dead=login_dead)
                handoffs = [json.loads(value)["reservation"].get("handoffMessage", "")
                            for kind, value in events if kind == "state"]
                self.assertTrue(any(cause in message for message in handoffs))
                self.assertTrue(any("Verify the recipient before any send"
                                    in message for message in handoffs))

    def test_missing_source_launcher_is_waited_for_before_refusal(self):
        source = "/usr/bin/claude"
        is_file = Path.is_file
        with patch.object(Path, "is_file",
                          autospec=True, side_effect=lambda path:
                          False if str(path) == source else is_file(path)), \
             patch.object(self.daemon, "_claude_launch_binary_ready", return_value=True) as ready:
            events = self._trace("idle-evacuation", source_binary=source)
        self.assertTrue(any(kind == "outcome" and json.loads(value)["moved"]
                            for kind, value in events))
        self.assertTrue(any(call.args[0] == source for call in ready.call_args_list))
