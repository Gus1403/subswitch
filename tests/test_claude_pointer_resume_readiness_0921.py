"""Offline regression coverage for managed Claude session-resume selection."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "daemon"))
import subswitchd
from claude_lanes import account_digest
import forge_execution


spec = importlib.util.spec_from_file_location(
    "claude_pointer_resume_readiness", ROOT / "bin/claude_pointer.py"
)
pointer = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = pointer
spec.loader.exec_module(pointer)


class Execed(Exception):
    pass


class ClaudePointerResumeReadinessTests(unittest.TestCase):
    session_id = "123e4567-45e2-423c-83cf-902fc99b4986"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config_root = self.root / "config"
        self.config_root.mkdir(mode=0o700)
        self.now = 1_789_700_000.0
        self.homes = []
        self.state = {
            "claudeLaneBindings": {},
            "claudeLaneVerifiedProfiles": {},
            "probeLedger": {"claude": {}},
        }
        for index in range(2):
            home = self.root / ("home-%d" % index)
            home.mkdir(mode=0o700)
            self.homes.append(home)
            # These tests isolate onboarding readiness; both candidate homes
            # already contain the conversation being resumed. Missing history
            # is exercised separately in test_resume_history_0922.
            project = home / "projects" / "fixture-project"
            project.mkdir(parents=True)
            (project / (self.session_id + ".jsonl")).write_text(
                json.dumps({"type": "user", "sessionId": self.session_id,
                            "message": {"role": "user", "content": "fixture"}}) + "\n"
            )
            token = "fixture-token-%d" % index
            identity = {
                "organizationUuid": "org-%d" % index,
                "email": "resume-%d@example.test" % index,
            }
            binding = {
                **identity,
                "digest": account_digest(identity["organizationUuid"], identity["email"]),
                "accessTokenDigest": hashlib.sha256(token.encode()).hexdigest(),
            }
            (home / ".credentials.json").write_text(json.dumps({
                **identity,
                "claudeAiOauth": {
                    "accessToken": token,
                    "refreshToken": token + "-refresh",
                    "expiresAt": (self.now + 3600) * 1000,
                },
            }))
            (home / ".credentials.json").chmod(0o600)
            slot = str(index + 1)
            self.state["claudeLaneBindings"][str(home)] = binding
            self.state["claudeLaneVerifiedProfiles"][slot] = binding.copy()
            self.state["probeLedger"]["claude"][slot] = {
                "source": "direct",
                "direct_reason": "success",
                "observed_at": self.now,
                "cache_identity": subswitchd._identity_digest(
                    subswitchd._claude_usage_identity(
                        identity["organizationUuid"], identity["email"]
                    )
                ),
                "windows": [
                    {"name": name, "used_percent": 20, "resets_at": self.now + 3600}
                    for name in ("fiveHour", "sevenDay", "scoped:Fable", "scoped:Opus")
                ],
            }
        self.config = {"claude": {
            "homes": [str(home) for home in self.homes],
            "lanes": [str(home) for home in self.homes],
            "laneMode": "enforce",
        }}
        (self.config_root / "config.json").write_text(json.dumps(self.config))
        (self.config_root / "state.json").write_text(json.dumps(self.state))

    @contextlib.contextmanager
    def launch(self, argv, *, tty=True):
        observed = {}

        def execv(binary, command):
            observed["binary"] = binary
            observed["argv"] = command
            observed["home"] = os.environ.get("CLAUDE_CONFIG_DIR")
            raise Execed

        with patch.dict(os.environ, {
            "SUBSWITCH_CONFIG_HOME": str(self.config_root),
        }, clear=True), \
             patch.multiple(subswitchd, **subswitchd.subswitch_paths(self.config_root)), \
             patch.object(pointer.time, "time", return_value=self.now), \
             patch.object(pointer.urllib.request, "urlopen", side_effect=AssertionError("network")), \
             patch.object(forge_execution.os, "execv", side_effect=execv), \
             patch.object(sys.stdout, "isatty", return_value=tty), \
             patch.object(sys, "argv", ["claude_pointer.py", "launch", "/fixture/claude", *argv]):
            yield observed

    def test_exact_resume_uses_ready_peer_and_preserves_model_and_permissions(self):
        self.homes[1].joinpath(".claude.json").write_text(
            json.dumps({"hasCompletedOnboarding": True})
        )
        with self.launch([
            "--resume", self.session_id,
            "--model", "claude-opus-5",
            "--permission-mode", "bypassPermissions",
        ]) as observed:
            with self.assertRaises(Execed):
                pointer.main()
        self.assertEqual(str(self.homes[1]), observed["home"])
        self.assertEqual([
            "/fixture/claude", "--resume", self.session_id,
            "--model", "claude-opus-5",
            "--permission-mode", "bypassPermissions",
        ], observed["argv"])

    def test_exact_resume_spellings_require_a_uuid_and_respect_terminal_options(self):
        exact_spellings = (
            ("--resume", self.session_id),
            ("--resume=" + self.session_id,),
            ("-r", self.session_id),
            ("-r" + self.session_id,),
        )
        for argv in exact_spellings:
            with self.subTest(argv=argv):
                self.assertTrue(pointer._exact_resume_launch(list(argv)))
        for argv in (
            ("--resume", "not-a-uuid"),
            ("--resume=not-a-uuid",),
            ("-r", "not-a-uuid"),
            ("-r=" + self.session_id,),
            ("-r=not-a-uuid",),
            ("-rnot-a-uuid",),
            ("--", "--resume", self.session_id),
            ("--system-prompt", "-r" + self.session_id),
        ):
            with self.subTest(argv=argv):
                self.assertFalse(pointer._exact_resume_launch(list(argv)))
        self.assertTrue(pointer._exact_resume_launch([
            "--resume", self.session_id, "--", "-rnot-a-uuid",
        ]))
        with patch.object(sys.stdout, "isatty", return_value=True):
            self.assertFalse(pointer._headless_launch([
                "--system-prompt", "-p", "-r" + self.session_id,
            ]))

    def test_resume_parser_uses_the_last_flag_and_consumes_option_values(self):
        cases = (
            (("--resume", self.session_id, "-r"), False),
            (("-r", "picker text", "--resume=" + self.session_id), True),
            (("--resume=" + self.session_id, "-r=picker text"), False),
            (("--name", "-p", "-r" + self.session_id), True),
            (("--print", "--", "-r" + self.session_id), False),
        )
        for argv, expected in cases:
            with self.subTest(argv=argv), patch.object(sys.stdout, "isatty", return_value=True):
                self.assertEqual(expected, pointer._exact_resume_launch(list(argv)))
        with patch.object(sys.stdout, "isatty", return_value=True):
            self.assertFalse(pointer._headless_launch([
                "--name", "-p", "-r" + self.session_id,
            ]))

    def test_hidden_required_value_flags_do_not_change_launch_semantics(self):
        flags = (
            "--system-prompt-file", "--append-system-prompt-file",
            "--permission-prompt-tool", "--append-subagent-system-prompt",
            "--append-subagent-system-prompt-file", "--agent-id", "--agent-name",
            "--agent-type", "--resume-session-at",
        )
        for flag in flags:
            with self.subTest(flag=flag), patch.object(sys.stdout, "isatty", return_value=True):
                self.assertFalse(pointer._exact_resume_launch([flag, "-r" + self.session_id]))
                self.assertFalse(pointer._headless_launch([flag, "-p", "-r" + self.session_id]))
                self.assertIsNone(pointer._requested_launch_model([flag, "--model=opus"]))
                self.assertEqual("Opus", pointer._requested_launch_model([flag, "-p", "--model", "opus"]))

    def test_background_and_non_tty_exact_resume_keep_headless_selection(self):
        for argv, tty in (
            (["-r" + self.session_id, "--background"], True),
            (["-r" + self.session_id, "--bg"], True),
            (["-r" + self.session_id], False),
        ):
            with self.subTest(argv=argv, tty=tty), self.launch(argv, tty=tty) as observed:
                with self.assertRaises(Execed):
                    pointer.main()
                self.assertEqual(str(self.homes[0]), observed["home"])
            selection = self.config_root / "claude-selection.json"
            if selection.exists():
                selection.unlink()

    def test_short_and_long_exact_resume_use_ready_peer(self):
        self.homes[1].joinpath(".claude.json").write_text(
            json.dumps({"hasCompletedOnboarding": True})
        )
        spellings = (
            ("--resume", self.session_id),
            ("--resume=" + self.session_id,),
            ("-r", self.session_id),
            ("-r" + self.session_id,),
        )
        for argv in spellings:
            with self.subTest(argv=argv), self.launch(list(argv)) as observed:
                with self.assertRaises(Execed):
                    pointer.main()
                self.assertEqual(str(self.homes[1]), observed["home"])
            selection = self.config_root / "claude-selection.json"
            if selection.exists():
                selection.unlink()

    def test_headless_exact_resume_keeps_existing_selection_without_onboarding(self):
        for headless in ("--print", "-p"):
            with self.subTest(headless=headless), self.launch([
                "-r" + self.session_id, headless,
            ]) as observed:
                with self.assertRaises(Execed):
                    pointer.main()
                self.assertEqual(str(self.homes[0]), observed["home"])
            selection = self.config_root / "claude-selection.json"
            if selection.exists():
                selection.unlink()

    def test_headless_exact_resume_keeps_legacy_fallback_without_onboarding(self):
        for headless in ("--print", "-p"):
            with self.subTest(headless=headless):
                (self.config_root / "claude-lane-journal.json").write_text("{}")
                with self.launch(["-r" + self.session_id, headless]) as observed:
                    with self.assertRaises(Execed):
                        pointer.main()
                self.assertEqual(str(self.homes[0]), observed["home"])
                (self.config_root / "claude-lane-journal.json").unlink()

    def test_interactive_exact_resume_uses_ready_legacy_fallback_for_degraded_state(self):
        self.homes[0].joinpath(".claude.json").write_text(
            json.dumps({"hasCompletedOnboarding": True})
        )
        (self.config_root / "claude-current").write_text(str(self.homes[0]) + "\n")
        (self.config_root / "claude-current").chmod(0o600)
        degraded = (
            ("handoff-recovery-pending", lambda: (self.config_root / "claude-lane-journal.json").write_text("{}")),
            ("usage-state-unavailable", lambda: (self.config_root / "state.json").unlink()),
            ("usage-state-unavailable", lambda: (self.config_root / "state.json").write_text("{")),
        )
        for reason, arrange in degraded:
            with self.subTest(reason=reason):
                arrange()
                with self.launch(["-r" + self.session_id]) as observed:
                    with self.assertRaises(Execed):
                        pointer.main()
                self.assertEqual(str(self.homes[0]), observed["home"])
                journal = self.config_root / "claude-lane-journal.json"
                if journal.exists():
                    journal.unlink()
                (self.config_root / "state.json").write_text(json.dumps(self.state))

    def test_interactive_degraded_fallback_prefers_initialized_stale_lane(self):
        self.homes[1].joinpath(".claude.json").write_text(
            json.dumps({"hasCompletedOnboarding": True})
        )
        self.state["probeLedger"]["claude"]["2"]["observed_at"] = self.now - 5000
        (self.config_root / "state.json").write_text(json.dumps(self.state))
        (self.config_root / "claude-current").write_text(str(self.homes[0]) + "\n")
        (self.config_root / "claude-current").chmod(0o600)
        with self.launch(["-r" + self.session_id]) as observed:
            with self.assertRaises(Execed):
                pointer.main()
        self.assertEqual(str(self.homes[1]), observed["home"])

    def test_interactive_exact_resume_preserves_unusable_legacy_fallback_error(self):
        for entry in self.state["probeLedger"]["claude"].values():
            for window in entry["windows"]:
                window["used_percent"] = 100
        (self.config_root / "state.json").write_text(json.dumps(self.state))
        stderr = io.StringIO()
        with self.launch(["-r" + self.session_id]) as observed, contextlib.redirect_stderr(stderr):
            self.assertEqual(1, pointer.main())
        self.assertEqual({}, observed)
        self.assertIn("no eligible Claude lane", stderr.getvalue())
        self.assertNotIn("interactive-ready", stderr.getvalue())

    def test_setup_login_and_first_new_launch_keep_uninitialized_home_available(self):
        for argv in (["auth", "login"], []):
            with self.subTest(argv=argv), self.launch(argv) as observed:
                with self.assertRaises(Execed):
                    pointer.main()
                self.assertEqual(str(self.homes[0]), observed["home"])
                selection = self.config_root / "claude-selection.json"
                if selection.exists():
                    selection.unlink()

    def test_resume_without_a_ready_eligible_lane_refuses_before_exec(self):
        stderr = io.StringIO()
        with self.launch(["--resume", self.session_id]) as observed, contextlib.redirect_stderr(stderr):
            self.assertEqual(1, pointer.main())
        self.assertEqual({}, observed)
        self.assertIn("no interactive-ready eligible Claude lane for resume", stderr.getvalue())
        self.assertNotIn("launch fallback", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
