"""A physical home must not inherit the previous account's quota wall."""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'daemon'))
import subswitchd


class HomeWallIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = str(Path(self.tmp.name).resolve())
        credential = Path(self.home) / '.credentials.json'
        credential.write_text(json.dumps({'claudeAiOauth': {'accessToken': 'new-token', 'refreshToken': 'test-refresh'}}))
        credential.chmod(0o600)
        self.state = subswitchd.default_state()
        self.wall = {'accountDigest': 'old-account', 'observedAt': 100., 'resetAt': 500.}
        self.state['providers']['claude']['walled'][self.home] = self.wall
        self.binding = {'digest': 'new-account', 'email': 'new@example.test',
                        'organizationUuid': 'new-org',
                        'accessTokenDigest': hashlib.sha256(b'new-token').hexdigest()}
        self.state.setdefault('claudeLaneBindings', {})[self.home] = self.binding

    def test_verified_new_occupant_does_not_inherit_old_wall(self):
        self.assertIsNone(subswitchd._claude_home_wall_latch(self.state, self.home, 200.))
        self.assertEqual(self.wall, self.state['providers']['claude']['walled'][self.home])
        # Account-level exhaustion remains attributed to its current slot.
        other_home = str(Path(self.home) / 'other')
        self.state['claudeLaneBindings'][other_home] = {'digest': 'old-account'}
        config = {'homes': [self.home, other_home]}
        self.assertEqual({'2': self.home}, subswitchd._claude_walled_slots(config, self.state, 200.))

    def test_same_account_with_refreshed_token_keeps_wall(self):
        self.binding['digest'] = 'old-account'
        self.assertEqual(self.wall, subswitchd._claude_home_wall_latch(self.state, self.home, 200.))

    def test_stale_binding_cannot_clear_current_wall(self):
        self.binding['accessTokenDigest'] = hashlib.sha256(b'previous-token').hexdigest()
        self.assertEqual(self.wall, subswitchd._claude_home_wall_latch(self.state, self.home, 200.))

    def test_unknown_binding_cannot_clear_wall(self):
        self.state['claudeLaneBindings'].clear()
        self.assertEqual(self.wall, subswitchd._claude_home_wall_latch(self.state, self.home, 200.))

    def test_legacy_wall_without_identity_remains_conservative(self):
        self.wall.pop('accountDigest')
        self.assertEqual(self.wall, subswitchd._claude_home_wall_latch(self.state, self.home, 200.))

    def test_expired_wall_does_not_block(self):
        self.binding['digest'] = 'old-account'
        self.assertIsNone(subswitchd._claude_home_wall_latch(self.state, self.home, 501.))
