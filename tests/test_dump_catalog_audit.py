import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class DumpCatalogAuditTests(unittest.TestCase):
    def test_curated_rvas_and_typeinfo_anchors_match_supplied_dump_exactly(self):
        script = ROOT / "tools" / "audit_dump_offsets.py"
        completed = subprocess.run([sys.executable, str(script)], cwd=ROOT,
                                   capture_output=True, text=True, timeout=30)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        report = json.loads((ROOT / "research" / "dump_validation_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["catalog"]["method_count"], 290)
        self.assertEqual(report["catalog"]["typeinfo_anchor_count"], 22)
        self.assertTrue(all(report["validation"].values()))
        self.assertEqual(sum(row["matched"] for row in report["methods"]), 290)
        self.assertEqual(sum(row["matched"] for row in report["typeinfo_anchors"]), 22)


if __name__ == "__main__":
    unittest.main(verbosity=2)
