import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("orbit_core", ROOT / "src" / "aims_orbit_core.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class DumpIndexTests(unittest.TestCase):
    def test_dump_counts_and_key_values(self):
        database = ROOT / "state" / "test_index.sqlite3"
        result = mod.index_dumps(database)
        self.assertEqual(result["kind_counts"]["RVA"], 147631)
        self.assertEqual(result["kind_counts"]["TYPEINFO"], 32811)
        checks = {
            "BattleCharacterModel.get_SkeletonModel": "0x926CA0",
            "BattleCameraModel.get_Position": "0x97E9F0",
            "PlayerRotationInputModel.SetRotation": "0xC51850",
            "Game.Battle.Entities.Player.BattleAssistance.AimAssistModel_TypeInfo": "0x00000001882027C8",
        }
        old_db = mod.DB_PATH
        mod.DB_PATH = database
        try:
            for symbol, value in checks.items():
                rows = mod.exact_symbol(symbol)
                expected_kind = "TYPEINFO" if "_TypeInfo" in symbol else "RVA"
                self.assertTrue(
                    any(row[0] == expected_kind and row[2] == value for row in rows),
                    msg=symbol,
                )
        finally:
            mod.DB_PATH = old_db


if __name__ == "__main__":
    unittest.main()
