import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / ".agents" / "skills" / "finals-tutor" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import bili_roots


class CacheDiscoveryTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        base = Path(scratch.name).resolve()
        self.home = base / "student"
        self.default = self.home / "Videos/bilibili"
        self.settings = base / "config"
        self.drive = base / "other"
        self.state = base / "state"
        for mock in (patch.object(Path, "home", return_value=self.home),
                     patch.object(bili_roots, "_client_settings", return_value=self.settings),
                     patch.object(bili_roots, "_drive_roots", return_value=[self.drive])):
            mock.start()
            self.addCleanup(mock.stop)

    def test_only_known_locations_without_client_settings(self):
        (self.home / "notes/archive/bilibili").mkdir(parents=True)
        self.assertEqual(list(bili_roots.candidate_roots(self.state)), [])
        self.default.mkdir(parents=True)
        self.assertEqual(list(bili_roots.candidate_roots(self.state)), [self.default])
        self.assertFalse(self.state.exists())

    def test_preference_and_fallback_across_sessions(self):
        explicit = self.home / "课程/缓存"
        configured = self.drive / "custom"
        common = self.drive / "bilibili"
        for folder in (explicit, self.default, configured, common, self.settings):
            folder.mkdir(parents=True)
        (self.settings / "settings.json").write_bytes(b"\xFF\xF0")
        (self.settings / "config.json").write_text(json.dumps({
            "downloadPath": str(configured), "offlineDir": str(self.default),
            "otherPath": str(self.settings),
        }), encoding="utf-8")
        bili_roots.remember_root(self.state, explicit)
        self.assertEqual(list(bili_roots.candidate_roots(self.state)),
                         [explicit, self.default, configured, common])
        self.assertEqual(list(bili_roots.candidate_roots(None)), [self.default, configured, common])
        bili_roots.remember_root(self.state, common)
        self.assertEqual(list(bili_roots.candidate_roots(self.state)), [common, self.default, configured])
        common.rmdir()
        self.assertEqual(list(bili_roots.candidate_roots(self.state)), [self.default, configured])

    def test_avoid_probing_network_and_parent_traversal(self):
        paths = [Path("//server/share/folder"), self.home / "../sibling", Path("relative")]
        with patch.object(bili_roots, "_locations", return_value=paths), \
                patch.object(Path, "is_dir", side_effect=AssertionError("unexpected probe")):
            self.assertEqual(list(bili_roots.candidate_roots(self.state)), [])
