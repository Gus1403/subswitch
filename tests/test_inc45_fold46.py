#!/usr/bin/env python3
"""Fold 46: stale-wall rejection, pane truth, and audited wall clearance."""

import ast
import contextlib
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
from unittest.mock import patch

from tests.test_subswitchd_unit import REPO_ROOT, SubswitchdTestCase


class ClaudeKeepaliveRawOutputTests(SubswitchdTestCase):
    def setUp(self):
        super().setUp()
        self.home = (Path(self.tempdir.name) / ".claude-1").resolve()
        self.home.mkdir()

    def _run(self, script):
        sandbox = Path(self.tempdir.name) / hashlib.sha256(
            script.encode("utf-8")
        ).hexdigest()[:10]
        sandbox.mkdir()
        claude = sandbox / "claude"
        control = sandbox / "subswitchctl"
        calls = sandbox / "control-calls"
        log = sandbox / "keepalive.log"
        claude.write_text("#!/bin/bash\n" + script, encoding="utf-8")
        control.write_text(
            "#!/bin/bash\nprintf '%s\\0' \"$@\" > \"$CONTROL_CALLS\"\n",
            encoding="utf-8",
        )
        claude.chmod(0o755)
        control.chmod(0o755)
        completed = subprocess.run(
            [str(REPO_ROOT / "bin" / "claude-keepalive"), str(self.home)],
            env={
                **os.environ,
                "SUBSWITCH_CLAUDE_BIN": str(claude),
                "SUBSWITCHCTL_BIN": str(control),
                "SUBSWITCH_KEEPALIVE_LOG": str(log),
                "CONTROL_CALLS": str(calls),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        return completed, calls, log

    def test_nul_banner_fails_closed_without_wall_hit(self):
        completed, calls, log = self._run(
            "printf \"You’ve hit\\000 your session limit · resets 8:30pm (UTC)\\n\"\n"
            "exit 17\n"
        )

        self.assertNotEqual(0, completed.returncode)
        self.assertFalse(calls.exists(), "NUL-corrupted output reached wall-hit")
        self.assertIn("control-bytes", log.read_text(encoding="utf-8"))

    def test_colour_wrapped_ok_is_success_after_control_sequence_stripping(self):
        completed, calls, _log = self._run(
            "printf '\\033[32mOK\\033[0m\\n'\nexit 0\n"
        )

        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertFalse(calls.exists())


class ClaudeResetPlausibilityTests(SubswitchdTestCase):
    HIT_AT = datetime(
        2026, 9, 3, 22, 3, tzinfo=timezone.utc
    ).timestamp() - 2 * 3600
    STALE_RESET = 1_788_549_600.0
    BANNER = "You've hit your session limit · resets 9:20pm (Europe/Berlin)"

    def setUp(self):
        super().setUp()
        self.home = (Path(self.tempdir.name) / ".claude-5").resolve()
        self.home.mkdir()
        self.config = {
            "notify": False,
            "claude": {"enabled": True, "homes": [str(self.home)]},
            "codex": {"enabled": False},
        }
        self.daemon.atomic_write(
            self.daemon.CONFIG_PATH, json.dumps(self.config) + "\n"
        )

    def test_kind_specific_plausibility_bounds(self):
        plausible = self.daemon._claude_reset_is_plausible
        self.assertTrue(plausible("session", self.HIT_AT, self.HIT_AT + 5 * 3600))
        self.assertFalse(plausible("session", self.HIT_AT, self.HIT_AT + 5 * 3600 + 1))
        for kind in ("usage", "fable"):
            self.assertTrue(plausible(kind, self.HIT_AT, self.HIT_AT + 7 * 86400))
            self.assertFalse(plausible(kind, self.HIT_AT, self.HIT_AT + 7 * 86400 + 1))

    def test_exact_stale_ce_st_banner_is_not_latched_or_counted_as_hit(self):
        self.assertEqual(
            self.STALE_RESET,
            self.daemon._parse_claude_reset_text(self.BANNER, self.HIT_AT),
        )
        output = io.StringIO()
        with patch.object(self.daemon.time, "time", return_value=self.HIT_AT), \
                contextlib.redirect_stdout(output):
            code = self.daemon.control_wall_hit(
                "claude", str(self.home), self.BANNER, "keepalive"
            )

        self.assertNotEqual(0, code)
        state = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        self.assertNotIn(str(self.home), state["providers"]["claude"]["walled"])
        self.assertEqual(0, state["operationalCounters"]["claude_wall_hits"])
        self.assertEqual(
            1, state["operationalCounters"]["claude_wall_stale_banners"]
        )

    def test_implausible_loaded_latch_is_cleared_with_audit_event(self):
        state = self.daemon.default_state()
        latch = {
            "accountId": "1",
            "observedAt": self.HIT_AT,
            "resetAt": self.STALE_RESET,
            "reason": "provider-wall",
            "fingerprint": "stale",
            "wallKind": "session",
            "wallStatus": self.BANNER,
            "resetSource": "banner",
        }
        state["providers"]["claude"]["walled"][str(self.home)] = latch
        state["providers"]["claude"]["exhausted"]["1"] = {
            "observedAt": self.HIT_AT,
            "resetAt": self.STALE_RESET,
            "reason": "provider-wall",
        }
        iid = self.daemon.incident_id(
            "claude", str(self.home), "walled-account"
        )
        state["incidents"][iid] = {
            "id": iid,
            "provider": "claude",
            "subject": str(self.home),
            "kind": "walled-account",
            "class": "session",
            "status": "open",
            "generation": 1,
            "openSent": True,
            "updatedAt": self.HIT_AT,
        }
        self.daemon.atomic_write(
            self.daemon.STATE_PATH, json.dumps(state, indent=2) + "\n"
        )
        loaded = self.daemon.default_state()
        with patch.object(self.daemon.time, "time", return_value=self.HIT_AT), \
                patch.object(
                    self.daemon, "notify",
                    side_effect=AssertionError("load clearance attempted delivery"),
                ):
            self.daemon._reload_tick_state(loaded)

        self.assertNotIn(
            str(self.home), loaded["providers"]["claude"]["walled"]
        )
        self.assertNotIn("1", loaded["providers"]["claude"]["exhausted"])
        self.assertEqual("resolved", loaded["incidents"][iid]["status"])
        self.assertEqual(
            "implausible-reset", loaded["incidents"][iid]["resolvedDetail"]
        )
        self.assertTrue(any(
            event.get("type") == "implausible-reset"
            and event.get("provider") == "claude"
            and str(self.home) in str(event.get("detail"))
            for event in loaded["operationalEvents"]
        ))


class ClaudePaneTruthClearanceTests(SubswitchdTestCase):
    NOW = datetime(2026, 9, 3, 20, 0, tzinfo=timezone.utc).timestamp()
    HOME = "/fixture/.claude-1"
    PANE = "%truth"
    WALL = (
        "You've hit your session limit · resets 10:00pm (UTC)\n"
        "/usage-credits to finish what you're working on.\n"
        "❯\n"
    )

    def _scan(self, state, now, capture):
        listing = (
            "%s\t77\tclaude\t400\tforge\tlive\t/work\t@1\t"
            "forge-shell forge\n"
        ) % self.PANE

        def command(arguments, **_kwargs):
            if arguments[0:2] == ["tmux", "list-panes"]:
                return 0, listing, ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                return 0, capture, ""
            return 0, "", ""

        info = {
            "home": self.HOME,
            "pids": ["77"],
            "claudePid": "77",
            "directChildPids": [],
        }
        with patch.object(self.daemon, "run_command", side_effect=command), \
                patch.object(self.daemon, "_pane_claude_info", return_value=info), \
                patch.object(self.daemon, "claude_live_uuid", return_value=("", None)):
            return self.daemon.scan_claude_panes(
                state, now, self.log, config={"homes": [self.HOME]}
            )

    def test_nonwall_samples_without_exact_progress_keep_account_latch(self):
        state = self.daemon.default_state()
        snapshot = self.daemon.ProviderSnapshot(
            "claude", "1", (self.daemon.AccountSnapshot("1"),)
        )
        config = {"homes": [self.HOME]}

        wall_hits = self._scan(state, self.NOW, self.WALL)
        self.assertEqual(1, len(wall_hits))
        self.daemon.apply_claude_wall_hits(
            snapshot, wall_hits, config, state, self.NOW
        )
        self.daemon.evaluate_wall_incidents(
            state, self.daemon.claude_wall_incident_hits(state, wall_hits),
            [], self.NOW, self.log, False,
        )
        iid = self.daemon.incident_id(
            "claude", self.HOME, "walled-account"
        )
        self.assertEqual("open", state["incidents"][iid]["status"])

        self.assertEqual([], self._scan(
            state, self.NOW + 60, "Working…\nturn summary changed\n"
        ))
        self.daemon.apply_claude_wall_hits(
            snapshot, [], config, state, self.NOW + 60
        )
        self.assertIn(self.HOME, state["providers"]["claude"]["walled"])

        self.assertEqual([], self._scan(
            state, self.NOW + 120,
            "Done. Context grew from 42k to 45k.\n❯ draft follow-up\n",
        ))
        with patch.object(
            self.daemon, "notify",
            side_effect=AssertionError("pane truth attempted delivery"),
        ):
            self.daemon.apply_claude_wall_hits(
                snapshot, [], config, state, self.NOW + 120
            )

        # A changed pane can be a draft or historical screen. Only the exact
        # holder's later model record or verified provider usage clears it.
        self.assertIn(self.HOME, state["providers"]["claude"]["walled"])
        self.assertEqual("open", state["incidents"][iid]["status"])


class ClaudeWallClearControlTests(SubswitchdTestCase):
    NOW = 1_788_465_000.0

    def setUp(self):
        super().setUp()
        self.home = (Path(self.tempdir.name) / ".claude-2").resolve()
        self.home.mkdir()
        config = {
            "notify": True,
            "claude": {"enabled": True, "homes": [str(self.home)]},
            "codex": {"enabled": False},
        }
        self.daemon.atomic_write(
            self.daemon.CONFIG_PATH, json.dumps(config) + "\n"
        )
        state = self.daemon.default_state()
        state["providers"]["claude"]["walled"][str(self.home)] = {
            "accountId": "1",
            "observedAt": self.NOW - 60,
            "resetAt": self.NOW + 3600,
            "reason": "provider-wall",
            "fingerprint": "operator-wall",
            "wallKind": "session",
            "wallStatus": "You've hit your session limit · resets 9:30pm (UTC)",
            "resetSource": "banner",
        }
        state["providers"]["claude"]["exhausted"]["1"] = {
            "observedAt": self.NOW - 60,
            "reason": "provider-wall",
        }
        iid = self.daemon.incident_id(
            "claude", str(self.home), "walled-account"
        )
        state["incidents"][iid] = {
            "id": iid,
            "provider": "claude",
            "subject": str(self.home),
            "kind": "walled-account",
            "class": "session",
            "status": "open",
            "generation": 1,
            "openSent": True,
            "updatedAt": self.NOW - 60,
        }
        self.daemon.atomic_write(
            self.daemon.STATE_PATH, json.dumps(state, indent=2) + "\n"
        )

    def test_wall_clear_is_locked_audited_and_silent(self):
        reason = "pane verified healthy by operator"
        observed_lock = []
        original = self.daemon._silently_clear_claude_wall

        def clear(*args, **kwargs):
            observed_lock.append(any(
                entry[0].is_held()
                for entry in self.daemon._CONTROL_LOCK_REGISTRY.values()
            ))
            return original(*args, **kwargs)

        output = io.StringIO()
        with patch.object(self.daemon.time, "time", return_value=self.NOW), \
                patch.object(
                    self.daemon, "notify",
                    side_effect=AssertionError("operator clear attempted delivery"),
                ), patch.object(
                    self.daemon, "_silently_clear_claude_wall", side_effect=clear
                ), contextlib.redirect_stdout(output):
            code = self.daemon.control_main([
                "wall-clear", "--provider", "claude", "--home", str(self.home),
                "--reason", reason,
            ])

        self.assertEqual(0, code)
        self.assertEqual([True], observed_lock)
        self.assertTrue(json.loads(output.getvalue())["cleared"])
        state = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        self.assertNotIn(str(self.home), state["providers"]["claude"]["walled"])
        self.assertEqual(
            1, state["operationalCounters"]["claude_wall_operator_clears"]
        )
        event = next(
            event for event in state["operationalEvents"]
            if event.get("type") == "wall-clear"
        )
        self.assertIn(reason, event["detail"])
        iid = self.daemon.incident_id(
            "claude", str(self.home), "walled-account"
        )
        self.assertEqual("resolved", state["incidents"][iid]["status"])
        self.assertFalse(state["incidents"][iid].get("resolveSent", False))

    def test_wall_clear_refuses_unknown_home(self):
        unknown = str((Path(self.tempdir.name) / ".claude-unknown").resolve())
        with patch.object(self.daemon.time, "time", return_value=self.NOW):
            code = self.daemon.control_main([
                "wall-clear", "--provider", "claude", "--home", unknown,
                "--reason", "wrong slot",
            ])

        self.assertNotEqual(0, code)
        state = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        self.assertEqual(
            0, state["operationalCounters"]["claude_wall_operator_clears"]
        )


class LockedTickChildInvariantTests(SubswitchdTestCase):
    """Nothing the locked tick launches may take ``control.lock`` itself."""

    @staticmethod
    def _module_functions(path):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        return source, {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

    @classmethod
    def _reaches(cls, functions, entry, target, seen=None):
        seen = set() if seen is None else seen
        if entry in seen:
            return False
        seen.add(entry)
        node = functions.get(entry)
        if node is None:
            return False
        for call in ast.walk(node):
            if not isinstance(call, ast.Call):
                continue
            if isinstance(call.func, ast.Name):
                name = call.func.id
            elif isinstance(call.func, ast.Attribute):
                name = call.func.attr
            else:
                continue
            if name == target or cls._reaches(functions, name, target, seen):
                return True
        return False

    def test_reset_refresh_child_is_proven_to_run_outside_the_locked_tick(self):
        fold44 = (REPO_ROOT / "tests" / "test_inc45_fold44.py").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            "test_reset_refresh_runs_after_unlock_and_child_wall_persists", fold44
        )
        self.assertIn("keepalive ran while tick held the lock", fold44)

    def test_locked_daemon_children_never_invoke_the_control_client(self):
        source, functions = self._module_functions(
            REPO_ROOT / "daemon" / "subswitchd.py"
        )
        locked_child_paths = {
            # Claude switching and its roster read-back go through the Linux
            # cswap compatibility surface, never through subswitchctl.
            "execute_switch": ("cswap",),
            "_run_claude_roster": ("claude_pointer.py",),
            # Delivery on this branch is one configured Linux command.
            "notify": ("_whatsapp_alert",),
            "_whatsapp_alert": ("SUBSWITCH_ALERT_COMMAND",),
        }
        for function, child_names in locked_child_paths.items():
            body = ast.get_source_segment(source, functions[function]) or ""
            self.assertNotIn("subswitchctl", body, function)
            self.assertTrue(
                any(name in body for name in child_names), function
            )
        self.assertNotIn(
            "subswitchctl",
            (REPO_ROOT / "bin" / "cswap").read_text(encoding="utf-8"),
        )

    def test_locked_roster_read_back_cannot_reach_the_control_client(self):
        _source, functions = self._module_functions(
            REPO_ROOT / "bin" / "claude_pointer.py"
        )
        # Soundness control: the probing renderer really does reach the client,
        # so a False below is evidence and not a broken walker.
        self.assertTrue(
            self._reaches(functions, "render_cswap_json", "_probe_cli")
        )
        self.assertFalse(
            self._reaches(functions, "render_cached_cswap_json", "_probe_cli")
        )


if __name__ == "__main__":
    import unittest

    unittest.main()
