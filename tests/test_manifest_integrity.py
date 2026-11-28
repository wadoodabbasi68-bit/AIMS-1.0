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

    def test_git_attributes_keep_hashed_text_files_lf_on_windows(self):
        attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8")
        self.assertRegex(
            attributes,
            r"(?m)^\*\s+text=auto\s+eol=lf\s*$",
            "manifest hashes raw bytes, so Git must preserve LF checkout on every OS",
        )

    def test_manifest_inputs_use_lf_line_endings(self):
        from audit_manifest import included_files

        crlf_files = [
            path.relative_to(ROOT).as_posix()
            for path in included_files(ROOT)
            if b"\r\n" in path.read_bytes()
        ]
        self.assertEqual(
            crlf_files,
            [],
            "Git checkout must preserve LF bytes because manifest hashes raw file contents",
        )


if __name__ == "__main__":
    unittest.main()
