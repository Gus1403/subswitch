"""Inherited Claude homes are replaceable only for proven headless walls."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import TestCase
from unittest.mock import patch

from tests.test_model_dispatch_0914 import ModelDispatchTests, pointer
import forge_execution


class ClaudeLaunchHomeTests(TestCase):
    def setUp(self):
        ModelDispatchTests.setUp(self)
        self.proc_root = self.root / "proc"
        self.proc_root.mkdir()

    def launch(self, inherited, argv, *, pin=False, tty=True,
               ancestor="matching", ancestor_home=None):
        observed = {}

        def execute(binary, arguments):
            observed.update(home=os.environ.get("CLAUDE_CONFIG_DIR"), argv=arguments)

        environment = {"CLAUDE_CONFIG_DIR": str(inherited)}
        environment["SUBSWITCH_CLAUDE_HOME_PIN"] = "1" if pin else "0"
        proc = self.proc_root / "4242"
        proc.mkdir(exist_ok=True)
        command = "claude" if ancestor != "none" else "bash"
        (proc / "stat").write_text(f"4242 ({command}) S 1 0 0 0\n")
        executable = proc / "exe"
        if executable.is_symlink():
            executable.unlink()
        executable.symlink_to("/usr/bin/claude" if ancestor != "none" else "/bin/bash")
        environ = proc / "environ"
        if environ.exists():
            environ.unlink()
        if ancestor != "unreadable":
            source_home = inherited if ancestor_home is None else ancestor_home
            environ.write_bytes(os.fsencode(f"CLAUDE_CONFIG_DIR={source_home}") + b"\0")
        with patch.dict(os.environ, environment), \
             patch.object(forge_execution, "_PROC_ROOT", self.proc_root, create=True), \
             patch.object(forge_execution.os, "getppid", return_value=4242), \
             patch.object(pointer.time, "time", return_value=self.now), \
             patch.object(sys.stdout, "isatty", return_value=tty), \
             patch.object(forge_execution.os, "execv", side_effect=execute), \
             patch.object(sys, "argv", ["claude_pointer.py", "launch", "/fake/claude", *argv]):
            self.assertEqual(0, pointer.main())
        return observed

    def test_walled_inherited_print_redirects(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            observed = self.launch(self.homes[0], ["-p", "--model", "claude-opus-5-5"])
        self.assertEqual(str(self.homes[1]), observed["home"])
        self.assertEqual(
            f"subswitch claude: CLAUDE_CONFIG_DIR={self.homes[0]} is exhausted; "
            f"using {self.homes[1]} (set SUBSWITCH_CLAUDE_HOME_PIN=1 to keep it)\n",
            stderr.getvalue())
        log = (self.config_root / "logs" / "shim.log").read_text()
        self.assertIn("event=stale-home-redirect provider=claude", log)
        self.assertIn("reason=exhausted", log)

    def test_explicit_different_walled_home_stays(self):
        observed = self.launch(self.homes[0], ["-p", "--model", "claude-opus-5-5"],
                               ancestor_home=self.homes[1])
        self.assertEqual(str(self.homes[0]), observed["home"])

    def test_preassigned_session_id_keeps_inherited_home(self):
        for option in (["--session-id", "123e4567-45e2-423c-83cf-902fc99b4986"],
                       ["--session-id=123e4567-45e2-423c-83cf-902fc99b4986"]):
            with self.subTest(option=option):
                observed = self.launch(self.homes[0], ["-p", *option,
                                                     "--model", "claude-opus-5-5"])
                self.assertEqual(str(self.homes[0]), observed["home"])

    def test_management_word_as_print_prompt_redirects(self):
        for prompt in ("auth", "mcp", "config"):
            with self.subTest(prompt=prompt):
                observed = self.launch(self.homes[0], ["-p", "--model",
                                                     "claude-opus-5-5", prompt])
                self.assertEqual(str(self.homes[1]), observed["home"])

    def test_background_launch_keeps_session_home(self):
        for option in ("--background", "--bg"):
            with self.subTest(option=option):
                observed = self.launch(self.homes[0], [option, "--model",
                                                     "claude-opus-5-5", "new task"])
                self.assertEqual(str(self.homes[0]), observed["home"])

    def test_malformed_nested_state_keeps_inherited_home(self):
        state_path = self.config_root / "state.json"
        state = json.loads(state_path.read_text())
        state["probeLedger"] = ["malformed"]
        state_path.write_text(json.dumps(state))
        observed = self.launch(self.homes[0], ["-p", "--model", "claude-opus-5-5"])
        self.assertEqual(str(self.homes[0]), observed["home"])

    def test_normalized_configured_lane_redirects(self):
        config_path = self.config_root / "config.json"
        config = json.loads(config_path.read_text())
        config["claude"]["lanes"][0] = str(self.homes[0]) + "/"
        config_path.write_text(json.dumps(config))
        observed = self.launch(self.homes[0], ["-p", "--model", "claude-opus-5-5"])
        self.assertEqual(str(self.homes[1]), observed["home"])

    def test_selector_failure_keeps_inherited_home(self):
        for error in (TypeError("invalid selector state"), KeyError("invalid selector state")):
            with self.subTest(error=type(error).__name__), \
                 patch.object(pointer, "select_launch_home", side_effect=error):
                observed = self.launch(self.homes[0], ["-p", "--model", "claude-opus-5-5"])
                self.assertEqual(str(self.homes[0]), observed["home"])

    def test_unwritable_redirect_log_keeps_inherited_home(self):
        (self.config_root / "logs").write_text("not a directory")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            observed = self.launch(self.homes[0], ["-p", "--model", "claude-opus-5-5"])
        self.assertEqual(str(self.homes[0]), observed["home"])
        self.assertEqual("", stderr.getvalue())

    def test_no_claude_ancestor_keeps_walled_home(self):
        observed = self.launch(self.homes[0], ["-p", "--model", "claude-opus-5-5"],
                               ancestor="none")
        self.assertEqual(str(self.homes[0]), observed["home"])

    def test_unreadable_ancestry_keeps_walled_home(self):
        observed = self.launch(self.homes[0], ["-p", "--model", "claude-opus-5-5"],
                               ancestor="unreadable")
        self.assertEqual(str(self.homes[0]), observed["home"])

    def test_eligible_inherited_print_stays(self):
        observed = self.launch(self.homes[1], ["--print", "--model", "claude-opus-5-5"])
        self.assertEqual(str(self.homes[1]), observed["home"])

    def test_explicit_pin_keeps_walled_home(self):
        observed = self.launch(self.homes[0], ["-p", "--model", "claude-opus-5-5"], pin=True)
        self.assertEqual(str(self.homes[0]), observed["home"])

    def test_unknown_eligibility_keeps_home(self):
        state_path = self.config_root / "state.json"
        state = json.loads(state_path.read_text())
        del state["probeLedger"]["claude"]["1"]
        state_path.write_text(json.dumps(state))
        observed = self.launch(self.homes[0], ["-p", "--model", "claude-opus-5-5"])
        self.assertEqual(str(self.homes[0]), observed["home"])

    def test_unknown_requested_model_keeps_home(self):
        observed = self.launch(self.homes[0], ["-p", "--model", "custom-model"])
        self.assertEqual(str(self.homes[0]), observed["home"])

    def test_unspecified_model_keeps_home(self):
        observed = self.launch(self.homes[1], ["-p"])
        self.assertEqual(str(self.homes[1]), observed["home"])

    def test_pending_handoff_keeps_inherited_home(self):
        (self.config_root / "claude-lane-journal.json").write_text("{}")
        observed = self.launch(self.homes[0], ["-p", "--model", "claude-opus-5-5"])
        self.assertEqual(str(self.homes[0]), observed["home"])

    def test_unverified_replacement_keeps_inherited_home(self):
        state_path = self.config_root / "state.json"
        state = json.loads(state_path.read_text())
        state["probeLedger"]["claude"]["2"]["observed_at"] = self.now - 2000
        state_path.write_text(json.dumps(state))
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            observed = self.launch(self.homes[0], ["-p", "--model", "claude-opus-5-5"])
        self.assertEqual(str(self.homes[0]), observed["home"])
        self.assertEqual("", stderr.getvalue())

    def test_interactive_resume_keeps_inherited_home(self):
        observed = self.launch(self.homes[0], ["--resume", "123e4567-45e2-423c-83cf-902fc99b4986",
                                                     "--model", "claude-opus-5-5"])
        self.assertEqual(str(self.homes[0]), observed["home"])

    def test_headless_session_target_keeps_inherited_home(self):
        for argv in (["-p", "--resume", "123e4567-45e2-423c-83cf-902fc99b4986",
                      "--model", "claude-opus-5-5"],
                     ["--continue", "-p", "--model", "claude-opus-5-5"]):
            with self.subTest(argv=argv):
                self.assertEqual(str(self.homes[0]), self.launch(self.homes[0], argv)["home"])

    def test_combined_short_flags_and_from_pr_keep_session_home(self):
        for argv in (["-pc", "--model", "claude-opus-5-5"],
                     ["-cp", "--model", "claude-opus-5-5"],
                     ["--from-pr", "42", "-p", "--model", "claude-opus-5-5"]):
            with self.subTest(argv=argv):
                self.assertEqual(str(self.homes[0]),
                                 self.launch(self.homes[0], argv, tty=False)["home"])

    def test_non_tty_management_commands_keep_home(self):
        for argv in (["mcp", "add", "fixture", "--model", "claude-opus-5-5"],
                     ["--model", "claude-opus-5-5", "auth", "status"],
                     ["config", "get", "model", "--model", "claude-opus-5-5"]):
            with self.subTest(argv=argv):
                self.assertEqual(str(self.homes[0]),
                                 self.launch(self.homes[0], argv, tty=False)["home"])

    def test_select_json_model_and_exclude(self):
        state_path = self.config_root / "state.json"
        state = json.loads(state_path.read_text())
        for window in state["probeLedger"]["claude"]["1"]["windows"]:
            if window["name"] == "scoped:Opus":
                window["used_percent"] = 0
        state_path.write_text(json.dumps(state))
        output = io.StringIO()
        with patch.object(pointer.time, "time", return_value=self.now), \
             patch.object(sys, "argv", ["claude_pointer.py", "select", "--model", "claude-opus-5-5",
                                         "--exclude", str(self.homes[0]), "--json"]), \
             contextlib.redirect_stdout(output):
            self.assertEqual(0, pointer.main())
        result = json.loads(output.getvalue())
        self.assertEqual(str(self.homes[1]), result["home"])
        self.assertEqual("Opus", result["model"])
        self.assertEqual(64, len(result["accountDigest"]))

    def test_legacy_select_is_plain_home(self):
        output = io.StringIO()
        with patch.object(pointer.time, "time", return_value=self.now), \
             patch.object(sys, "argv", ["claude_pointer.py", "select"]), \
             contextlib.redirect_stdout(output):
            self.assertEqual(0, pointer.main())
        self.assertEqual(str(self.homes[0]) + "\n", output.getvalue())

    def test_excluded_home_is_not_ranked_in_degraded_fallback(self):
        state_path = self.config_root / "state.json"
        state = json.loads(state_path.read_text())
        for window in state["probeLedger"]["claude"]["1"]["windows"]:
            if window["name"] == "scoped:Opus":
                window["used_percent"] = 0
        state_path.write_text(json.dumps(state))
        with patch.object(pointer.time, "time", return_value=self.now + 2000):
            self.assertEqual(self.homes[1], pointer.select_launch_home(
                "Opus", exclude=[self.homes[0]]))

    def test_select_json_corrupt_state_fails_cleanly(self):
        (self.config_root / "state.json").write_text("{")
        stderr = io.StringIO()
        with patch.object(sys, "argv", ["claude_pointer.py", "select", "--json",
                                         "--model", "claude-opus-5-5"]), \
             contextlib.redirect_stderr(stderr):
            self.assertEqual(1, pointer.main())
        self.assertIn("subswitch claude:", stderr.getvalue())

    def test_select_json_accepts_verified_retained_fallback(self):
        state_path = self.config_root / "state.json"
        state = json.loads(state_path.read_text())
        state["probeLedger"]["claude"]["2"]["observed_at"] = self.now - 2000
        state_path.write_text(json.dumps(state))
        output = io.StringIO()
        with patch.object(pointer.time, "time", return_value=self.now), \
             patch.object(sys, "argv", ["claude_pointer.py", "select", "--json",
                                         "--model", "claude-opus-5-5"]), \
             contextlib.redirect_stdout(output):
            self.assertEqual(0, pointer.main())
        self.assertEqual(str(self.homes[1]), json.loads(output.getvalue())["home"])

    def test_keepalive_pins_its_specific_home(self):
        fake = self.root / "fake-claude"
        marker = self.root / "pin-marker"
        fake.write_text('#!/usr/bin/env bash\nprintf "%s" "$SUBSWITCH_CLAUDE_HOME_PIN" > "$PIN_MARKER"\nprintf "OK\\n"\n')
        fake.chmod(0o700)
        environment = dict(os.environ, SUBSWITCH_CONFIG_HOME=str(self.config_root),
                           SUBSWITCH_CLAUDE_BIN=str(fake), PIN_MARKER=str(marker),
                           SUBSWITCH_KEEPALIVE_LOG=str(self.root / "keepalive.log"))
        environment.pop("SUBSWITCH_PREVENTIVE_REFRESH", None)
        result = subprocess.run([str(Path(__file__).resolve().parents[1] / "bin/claude-keepalive"),
                                 str(self.homes[0])], env=environment, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("1", marker.read_text())
