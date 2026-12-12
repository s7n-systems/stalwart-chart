"""WebUI bundle compatibility rules, mirroring Stalwart's manifest check."""
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('webui_compat', Path(__file__).resolve().parents[1] / 'scripts/webui_compat.py')
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)


class CompatChecks(unittest.TestCase):
    def test_current_bundle_loads(self):
        self.assertEqual(c.check({'id': 'webui', 'version': '2.1.1', 'minServerVersion': '1.0.0'}, 'v1.2.0', '2.1.1'), [])

    def test_newer_server_requirement_is_refused(self):
        problems = c.check({'id': 'webui', 'version': '2.3.0', 'minServerVersion': '1.3.0'}, 'v1.2.0')
        self.assertTrue(any('needs Stalwart 1.3.0' in p for p in problems), problems)
        self.assertEqual(c.check({'id': 'webui', 'version': '2.3.0', 'minServerVersion': '1.2.0'}, 'v1.2.0'), [])

    def test_other_major_is_refused(self):
        problems = c.check({'id': 'webui', 'version': '3.0.0', 'minServerVersion': '1.0.0'}, 'v1.2.0')
        self.assertTrue(any('loads WebUI 2.x' in p for p in problems), problems)

    def test_unknown_server_major_asks_for_the_table(self):
        problems = c.check({'id': 'webui', 'version': '3.0.0'}, 'v2.0.0')
        self.assertTrue(any('extend WEBUI_MAJOR' in p for p in problems), problems)

    def test_wrong_id_and_version_mismatch(self):
        problems = c.check({'id': 'other', 'version': '2.1.0'}, 'v1.2.0', '2.1.1')
        self.assertEqual(len(problems), 2, problems)


if __name__ == '__main__':
    unittest.main()
