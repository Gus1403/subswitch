"""Readiness caches must invalidate when local target settings change."""

import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd as d


class CachedReadinessTests(unittest.TestCase):
    def test_target_onboarding_change_is_seen_on_next_check(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            settings = home / ".claude.json"
            settings.write_text('{"hasCompletedOnboarding":true}')
            self.assertEqual((True, "ok"),
                             d._claude_automatic_replacement_home_ready(root))
            stamp = settings.stat()
            settings.write_text('{"hasCompletedOnboarding":null}')
            os.utime(settings, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000))
            self.assertEqual("target-interactive-onboarding-incomplete",
                             d._claude_automatic_replacement_home_ready(root)[1])

    def test_permission_change_is_seen_on_next_check(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "source"
            target = Path(root) / "target"
            source.mkdir()
            target.mkdir()
            for home in (source, target):
                (home / "settings.json").write_text('{"defaultMode":"normal"}')
            self.assertTrue(d._claude_permission_settings_match(str(source), str(target)))
            settings = target / "settings.json"
            stamp = settings.stat()
            settings.write_text('{"defaultMode":"bypass"}')
            os.utime(settings, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000))
            self.assertFalse(d._claude_permission_settings_match(str(source), str(target)))


if __name__ == "__main__":
    unittest.main()
