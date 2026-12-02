"""Provider-proven identity observation must work without credential rotation."""
import hashlib
import json
from pathlib import Path
from unittest.mock import patch
from tests.test_subswitchd_unit import SubswitchdTestCase


class ShadowIdentityTests(SubswitchdTestCase):
    def check_binding(self, matching):
        home = Path(self.tempdir.name) / "shadow-home"
        home.mkdir(mode=0o700)
        credential = home / ".credentials.json"
        credential.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "fixture-current-token", "refreshToken": "fixture-refresh",
            "expiresAt": 4102444800000}}))
        credential.chmod(0o600)
        before = credential.read_bytes()
        token = "fixture-current-token" if matching else "fixture-previous-token"
        digest = self.d.account_digest("fixture-org", "shadow@example.test")
        state = self.d.default_state()
        state["claudeLaneVerifiedProfiles"] = {"1": {
            "email": "shadow@example.test", "organizationUuid": "fixture-org",
            "digest": digest, "accessTokenDigest": hashlib.sha256(token.encode()).hexdigest(),
            "at": 990.0}}
        payload = {"accounts": [{"number": 1, "email": "wrong-cache@example.test"}]}
        config = {"homes": [str(home)], "lanes": [str(home)], "laneMode": "shadow"}
        with patch.object(self.d, "_locked_credential_claude_profile", side_effect=AssertionError("unverified fallback")), \
             patch.object(self.d, "_probe_backed_claude_profile", side_effect=AssertionError("unverified fallback")):
            self.d._sync_claude_lane_bindings(config, state, payload, 1000.0, bootstrap=True)
        self.assertEqual(before, credential.read_bytes())
        binding = state.get("claudeLaneBindings", {}).get(str(home))
        if matching:
            self.assertIsNotNone(binding)
            self.assertEqual(digest, binding["digest"])
            self.assertEqual(990.0, binding["credentialChangedAt"])
            self.assertEqual("shadow@example.test", payload["accounts"][0]["email"])
        else:
            self.assertIsNone(binding)

    def test_shadow_records_current_provider_identity_without_rotating(self):
        self.check_binding(True)

    def test_shadow_never_relabels_a_changed_token_with_the_old_binding(self):
        state = self.d.default_state()
        home = str(Path(self.tempdir.name) / "changed-home")
        Path(home).mkdir(mode=0o700)
        credential = Path(home) / ".credentials.json"
        credential.write_text(json.dumps({"claudeAiOauth": {"accessToken": "new-token"}}))
        credential.chmod(0o600)
        state["claudeLaneBindings"] = {home: {"digest": "old-digest", "email": "old@example.test",
            "organizationUuid": "old-org", "accessTokenDigest": "old-token"}}
        payload = {"accounts": [{"number": 1, "email": "current-cache@example.test"}]}
        with patch.object(self.d, "_locked_verified_claude_profile", return_value=None):
            self.d._sync_claude_lane_bindings(
                {"homes": [home], "lanes": [home], "laneMode": "shadow"}, state, payload, 1000.0)
        self.assertEqual("current-cache@example.test", payload["accounts"][0]["email"])
        self.assertNotIn("old-digest", state.get("claudeLaneAccounts", {}))

    def test_shadow_does_not_promote_a_profile_for_an_old_token(self):
        self.check_binding(False)

    def test_new_evaluation_clears_an_obsolete_runtime_deferral(self):
        state = self.d.default_state()
        state["claudePanes"] = {"%fixture": {"resumeDeferredReason": "runtime-settings-unproven"}}
        result = self.d.PolicyResult((), self.d.PolicyState(), ())
        with patch.object(self.d, "reconcile_claude_replacement_reservations"):
            moved = self.d.resume_claude_panes(
                [{"pane": "%fixture", "accountId": "1", "home": "/fixture-source"}],
                result, {"watcher": {"autoResume": True, "resumeMode": "enforce"}},
                state, 1000.0, True, self.log, inventory_source=lambda: {})
        self.assertEqual([], moved)
        self.assertNotEqual("runtime-settings-unproven",
                            state["claudePanes"]["%fixture"].get("resumeDeferredReason"))
