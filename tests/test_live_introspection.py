from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from aims_orbit_next.live_introspection import (
    AnchorProbe,
    GetterFieldCandidate,
    LiveGameAssemblyInspector,
    analyze_simple_x64_getter,
    expected_runtime_class_names,
    load_method_rvas,
    load_typeinfo_anchors,
    typeinfo_va_to_rva,
)
from aims_orbit_next.runtime_discovery import fingerprint_file

ROOT = Path(__file__).resolve().parents[1]


class LiveIntrospectionTests(unittest.TestCase):
    def test_typeinfo_dump_parser_reads_current_anchors(self):
        rows = load_typeinfo_anchors(ROOT / "data" / "dumps" / "TYPEINFO_DUMP.txt")
        by_name = {row.symbol: row.preferred_va for row in rows}
        self.assertEqual(
            by_name["Models.Models.BattleCharacter.BattleCharacterModel_TypeInfo"],
            0x18823FFD0,
        )
        self.assertEqual(
            by_name["Models.Models.Skeleton.SkeletonModel_TypeInfo"],
            0x188246380,
        )

    def test_typeinfo_va_is_converted_using_image_base(self):
        self.assertEqual(typeinfo_va_to_rva(0x18823FFD0, 0x180000000, 0x9000000), 0x823FFD0)

    def test_typeinfo_outside_module_is_rejected(self):
        with self.assertRaises(Exception):
            typeinfo_va_to_rva(0x18823FFD0, 0x180000000, 0x8000000)

    def test_current_method_catalog_is_loaded(self):
        methods = load_method_rvas(ROOT / "research" / "aim_runtime_symbols.json")
        self.assertEqual(methods["BattleCharacterModel.get_SkeletonModel"], 0x926CA0)
        self.assertEqual(methods["PlayerRotationInputModel.SetRotation"], 0xC51850)

    def test_expanded_catalog_includes_live_rig_and_transform_methods(self):
        methods = load_method_rvas(ROOT / "research" / "aim_runtime_symbols.json")
        self.assertEqual(methods["BattleCharacterModel.get_CenterPosition"], 0x926BC0)
        self.assertEqual(methods["BattleCharacterModel.get_Animator"], 0x926C00)
        self.assertEqual(methods["Animator.GetBoneTransform"], 0x621A2B0)
        self.assertEqual(methods["Transform.GetChild"], 0x6326450)
        self.assertEqual(methods["Transform.GetParent"], 0x63267A0)

    def test_unity_typeinfo_anchors_are_loaded(self):
        rows = load_typeinfo_anchors(ROOT / "data" / "dumps" / "TYPEINFO_DUMP.txt")
        names = {row.symbol for row in rows}
        self.assertIn("UnityEngine.Transform_TypeInfo", names)
        self.assertIn("UnityEngine.Animator_TypeInfo", names)

    def test_pointer_field_match_requires_verified_target_class_pointer(self):
        class FakeSession:
            def read_address(self, address, length):
                memory = {0x100030: struct.pack("<Q", 0x200000),
                          0x200000: struct.pack("<Q", 0x12345678)}
                if address not in memory or len(memory[address]) != length:
                    raise RuntimeError("unmapped fake address")
                return memory[address]

        inspector = object.__new__(LiveGameAssemblyInspector)
        inspector.session = FakeSession()
        inspector.anchors = []
        target_symbol = "Example.Target_TypeInfo"
        from aims_orbit_next.live_introspection import TypeInfoAnchor
        inspector.anchors.append(TypeInfoAnchor(target_symbol, 0x180001000, 1))
        inspector.probe_anchor = lambda anchor: AnchorProbe(
            anchor.symbol, anchor.preferred_va, 0x1000, 0x180001000,
            0x12345678, True, True, 0x10, "verified"
        )
        inspector.resolve_getter_candidates = lambda names: {
            "Example.Owner.get_Target": [GetterFieldCandidate(0x30, 8, 0, "48 8B 41 30", "qword")]
        }
        matches = inspector.corroborate_pointer_field([0x100000], "Example.Owner.get_Target", target_symbol)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].displacement, 0x30)
        self.assertEqual(matches[0].support_count, 1)

    def test_simple_qword_getter_extracts_disp8(self):
        code = bytes.fromhex("48 8B 81 A0 00 00 00 C3")
        hits = analyze_simple_x64_getter(code)
        self.assertEqual([(x.displacement, x.width, x.kind) for x in hits], [(0xA0, 8, "qword")])

    def test_simple_bool_getter_extracts_disp8(self):
        code = bytes.fromhex("0F B6 41 58 C3")
        hits = analyze_simple_x64_getter(code)
        self.assertEqual([(x.displacement, x.width, x.kind) for x in hits], [(0x58, 1, "byte")])

    def test_simple_dword_getter_extracts_disp32(self):
        code = bytes.fromhex("8B 81 20 01 00 00 C3")
        hits = analyze_simple_x64_getter(code)
        self.assertEqual([(x.displacement, x.width, x.kind) for x in hits], [(0x120, 4, "dword")])

    def test_immediate_byte_that_looks_like_ret_does_not_terminate_getter_scan(self):
        # B8 consumes its 4-byte immediate, including the embedded C3 byte.
        code = bytes.fromhex("B8 C3 00 00 00 48 8B 41 20 C3")
        hits = analyze_simple_x64_getter(code)
        self.assertEqual([(x.displacement, x.width, x.kind) for x in hits], [(0x20, 8, "qword")])

    def test_opcode_looking_immediate_bytes_are_not_decoded_as_instructions(self):
        # The apparent MOV bytes are the immediate of MOV EAX, imm32.
        code = bytes.fromhex("B8 48 8B 41 20 C3")
        self.assertEqual(analyze_simple_x64_getter(code), [])

    def test_getter_scanner_handles_endbr64_before_field_load(self):
        code = bytes.fromhex("F3 0F 1E FA 48 8B 41 30 C3")
        hits = analyze_simple_x64_getter(code)
        self.assertEqual([(x.displacement, x.kind) for x in hits], [(0x30, "qword")])

    def test_vector_getter_scanner_recognizes_movaps_field_load(self):
        code = bytes.fromhex("0F 28 82 80 00 00 00 C3")
        hits = analyze_simple_x64_getter(code)
        self.assertEqual([(x.displacement, x.width, x.kind, x.base_register) for x in hits],
                         [(0x80, 16, "vector128", "rdx")])

    def test_getter_scanner_recognizes_movsxd_dword_field(self):
        code = bytes.fromhex("48 63 41 28 C3")
        hits = analyze_simple_x64_getter(code)
        self.assertEqual([(x.displacement, x.width, x.kind) for x in hits], [(0x28, 4, "dword")])

    def test_pe_fingerprint_extracts_imagebase(self):
        image = bytearray(1024)
        image[:2] = b"MZ"
        struct.pack_into("<I", image, 0x3C, 0x80)
        image[0x80:0x84] = b"PE\0\0"
        struct.pack_into("<HI", image, 0x84, 0x8664, 0x12345678)
        optional = 0x80 + 24
        struct.pack_into("<H", image, optional, 0x20B)
        struct.pack_into("<Q", image, optional + 24, 0x180000000)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "GameAssembly.dll"
            path.write_bytes(image)
            fp = fingerprint_file(path)
        self.assertEqual(fp.pe_image_base, 0x180000000)

    def test_generic_typeinfo_name_aliases_match_runtime_generic_definitions(self):
        self.assertIn("Dictionary`2", expected_runtime_class_names(
            "System.Collections.Generic.Dictionary_int__BattleCharacterModel__TypeInfo"
        ))
        self.assertIn("List`1", expected_runtime_class_names(
            "System.Collections.Generic.List_BattleCharacterModel__TypeInfo"
        ))


if __name__ == "__main__":
    unittest.main()
