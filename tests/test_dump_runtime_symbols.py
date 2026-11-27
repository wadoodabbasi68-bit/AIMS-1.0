import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class DumpRuntimeSymbolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rvas = {}
        pattern = re.compile(r"^\s*(.+?)\s*=\s*(0x[0-9a-fA-F]+)\s*$")
        with (ROOT / "data/dumps/AllDumpedRVA.txt").open(encoding="utf-8", errors="replace") as handle:
            for line_no, line in enumerate(handle, 1):
                match = pattern.match(line)
                if match:
                    cls.rvas[match.group(1)] = ("0x" + match.group(2)[2:].upper(), line_no)
        cls.symbol_file = json.loads((ROOT / "research/aim_runtime_symbols.json").read_text(encoding="utf-8"))

    def test_skeleton_getter_and_bone_methods_match_current_dump(self):
        expected = {
            "BattleCharacterModel.get_SkeletonModel": "0x926CA0",
            "BattleCharacterModel.get_SkeletonAnimationModel": "0x926D30",
            "SkeletonModel.GetBoneData": "0x48C0760",
            "SkeletonModel.GetBonesData": "0x48C09E0",
            "SkeletonModel.GetLocalPositionOrientation": "0x48C0B60",
            "PlayerSkeletonUpdater.Update": "0xA97A50",
        }
        for symbol, value in expected.items():
            self.assertEqual(self.rvas[symbol][0], value, symbol)

    def test_camera_forward_and_rotation_are_current_dump_values(self):
        self.assertEqual(self.rvas["BattleCameraModel.get_Forward"][0], "0xAB73E0")
        self.assertEqual(self.rvas["PlayerRotationInputModel.SetRotation"][0], "0xC51850")

    def test_symbol_reference_file_cites_exact_source_lines(self):
        for ref in self.symbol_file["method_rvas"]:
            self.assertEqual(self.rvas[ref["symbol"]][0], ref["value"])
            self.assertEqual(self.rvas[ref["symbol"]][1], ref["line"])

    def test_rva_catalog_does_not_claim_field_offsets(self):
        self.assertIn("not managed instance-field offsets", self.symbol_file["important_distinction"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
