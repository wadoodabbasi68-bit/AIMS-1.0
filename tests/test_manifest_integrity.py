import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from audit_manifest import verify_manifest  # noqa: E402


class ManifestIntegrityTests(unittest.TestCase):
    def test_native_launcher_manifest_matches_project_files(self):
        checked, errors = verify_manifest(ROOT)
        self.assertEqual(errors, [])
        self.assertGreaterEqual(checked, 4)


if __name__ == "__main__":
    unittest.main()
