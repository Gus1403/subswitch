"""Guarded selector coverage for interactive exact-resume transcript affinity."""

import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "daemon"))
import subswitchd
from claude_lanes import account_digest


spec = importlib.util.spec_from_file_location(
    "claude_pointer_resume_history_0922", ROOT / "bin" / "claude_pointer.py"
)
pointer = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = pointer
spec.loader.exec_module(pointer)


class ResumeHistory0922Tests(unittest.TestCase):
    session_id = "123e4567-557f-4ad5-87a6-478cdb363e64"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config_root = self.root / "config"
        self.config_root.mkdir(mode=0o700)
        self.now = time.time()
        self.homes = [self.root / "home-0", self.root / "home-1"]
        self.state = {
            "claudeLaneBindings": {},
            "claudeLaneVerifiedProfiles": {},
            "probeLedger": {"claude": {}},
        }
        for index, home in enumerate(self.homes):
            home.mkdir(mode=0o700)
            token = "fixture-token-%d" % index
            organization = "org-%d" % index
            email = "resume-%d@example.test" % index
            binding = {
                "organizationUuid": organization,
                "email": email,
                "digest": account_digest(organization, email),
                "accessTokenDigest": hashlib.sha256(token.encode()).hexdigest(),
            }
            (home / ".credentials.json").write_text(json.dumps({
                "organizationUuid": organization,
                "email": email,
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
                    subswitchd._claude_usage_identity(organization, email)
                ),
                "windows": [
                    {"name": name, "used_percent": 10 + index * 30,
                     "resets_at": self.now + 3600}
                    for name in ("fiveHour", "sevenDay", "scoped:Fable", "scoped:Opus")
                ],
            }
            (home / ".claude.json").write_text(
                json.dumps({"hasCompletedOnboarding": True})
            )
        self.config = {"claude": {
            "homes": [str(home) for home in self.homes],
            "lanes": [str(home) for home in self.homes],
            "laneMode": "enforce",
        }}
        self._save_state()

    def _save_state(self):
        (self.config_root / "config.json").write_text(json.dumps(self.config))
        (self.config_root / "state.json").write_text(json.dumps(self.state))

    @contextlib.contextmanager
    def exact_resume(self):
        with patch.dict(os.environ, {"SUBSWITCH_CONFIG_HOME": str(self.config_root)}, clear=True), \
             patch.object(pointer.time, "time", return_value=self.now), \
             patch.object(sys.stdout, "isatty", return_value=True), \
             pointer._launch_model_context(None, ["--resume", self.session_id]):
            yield

    def _write_shared_history(self):
        shared_projects = self.root / "shared-history" / "projects"
        transcript = shared_projects / "-fixture-project" / (self.session_id + ".jsonl")
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({"type": "user", "sessionId": self.session_id,
                                          "message": {"role": "user", "content": "fixture"}}) + "\n")
        self.homes[1].joinpath("projects").symlink_to(shared_projects)

    def test_exact_resume_skips_higher_capacity_initialized_home_without_uuid_history(self):
        self._write_shared_history()

        with self.exact_resume():
            selected = pointer.select_launch_home()

        self.assertEqual(self.homes[1], selected)

    def test_exact_resume_refuses_when_no_initialized_home_has_the_exact_uuid(self):
        with self.exact_resume(), self.assertRaisesRegex(
            pointer.PointerError, "interactive-ready eligible Claude lane for resume"
        ):
            pointer.select_launch_home()

    def test_exact_resume_with_lane_dispatch_disabled_refuses_historyless_pointer(self):
        self.config["claude"]["lanes"] = []
        self._save_state()
        pointer_path = self.config_root / "claude-current"
        pointer_path.write_text(str(self.homes[0]) + "\n")
        pointer_path.chmod(0o600)

        with self.exact_resume(), self.assertRaisesRegex(
            pointer.PointerError, "interactive-ready eligible Claude lane for resume"
        ):
            pointer.select_launch_home()

    def test_degraded_exact_resume_retains_initialized_pointer_with_confined_uuid_history(self):
        shared_projects = self.root / "shared-history" / "projects"
        transcript = shared_projects / "-fixture-project" / (self.session_id + ".jsonl")
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({"type": "user", "sessionId": self.session_id,
                                          "message": {"role": "user", "content": "fixture"}}) + "\n")
        self.homes[0].joinpath("projects").symlink_to(shared_projects)
        pointer_path = self.config_root / "claude-current"
        pointer_path.write_text(str(self.homes[0]) + "\n")
        pointer_path.chmod(0o600)
        (self.config_root / "state.json").unlink()

        with self.exact_resume():
            selected = pointer.select_launch_home()

        self.assertEqual(self.homes[0], selected)


    def test_uppercase_uuid_is_canonicalized_for_lookup(self):
        self._write_shared_history()
        for args in [["--resume", self.session_id.upper()], ["--resume=" + self.session_id.upper()], ["-r" + self.session_id.upper()]]:
            self.assertEqual(self.session_id, pointer._exact_resume_session_id(args))

    def test_unusable_transcript_is_not_resume_ready(self):
        path = self.homes[0] / "projects" / "fixture" / (self.session_id + ".jsonl")
        path.parent.mkdir(parents=True)
        for content in ["", "not-json\n", '{"type":"progress"}\n', json.dumps({"type":"user", "sessionId":"other", "message":{"content":"fixture"}})]:
            path.write_text(content)
            self.assertFalse(pointer._interactive_resume_home_ready(self.homes[0], self.session_id))
        path.unlink()
        path.mkdir()
        self.assertFalse(pointer._interactive_resume_home_ready(self.homes[0], self.session_id))


if __name__ == "__main__":
    unittest.main()
