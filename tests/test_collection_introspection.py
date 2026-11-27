import struct
import unittest

from aims_orbit_next.collection_introspection import (
    discover_character_arrays,
    parse_character_array,
)


class CollectionIntrospectionTests(unittest.TestCase):
    def _memory(self):
        return {}

    def _reader(self, memory):
        def read(address, length):
            for base, data in memory.items():
                offset = address - base
                if 0 <= offset and offset + length <= len(data):
                    return bytes(data[offset:offset + length])
            raise RuntimeError(f"unmapped synthetic address 0x{address:X}")
        return read

    def _make_array(self, memory, array_address, array_class, members):
        data = bytearray(0x20 + 8 * len(members))
        struct.pack_into("<Q", data, 0x00, array_class)
        struct.pack_into("<Q", data, 0x08, 0)  # monitor
        struct.pack_into("<Q", data, 0x10, 0)  # SZ-array bounds
        struct.pack_into("<Q", data, 0x18, len(members))
        for index, member in enumerate(members):
            struct.pack_into("<Q", data, 0x20 + index * 8, member)
        memory[array_address] = data

    def test_direct_battle_character_array_is_validated(self):
        memory = self._memory()
        array = 0x200000
        array_class = 0x400000
        members = (0x500000, 0x500100)
        self._make_array(memory, array, array_class, members)
        view = parse_character_array(
            array, expected_array_class=array_class,
            known_character_instances=members, read_memory=self._reader(memory),
        )
        self.assertIsNotNone(view)
        self.assertEqual(view.count, 2)
        self.assertEqual(view.members, members)
        self.assertTrue(view.direct_array)

    def test_list_backing_array_field_is_discovered_without_fixed_offset(self):
        memory = self._memory()
        collection = 0x100000
        array = 0x200000
        array_class = 0x400000
        members = (0x500000, 0x500100, 0x500200)
        self._make_array(memory, array, array_class, members)
        object_data = bytearray(0x300)
        struct.pack_into("<Q", object_data, 0x00, 0x410000)  # List<T> class
        struct.pack_into("<Q", object_data, 0x78, array)
        memory[collection] = object_data

        views = discover_character_arrays(
            (collection,), expected_array_class=array_class,
            known_character_instances=members, read_memory=self._reader(memory),
        )
        self.assertEqual(len(views), 1)
        self.assertEqual(views[0].array_address, array)
        self.assertEqual(views[0].source_field_offset, 0x78)
        self.assertFalse(views[0].direct_array)
        self.assertEqual(views[0].members, members)

    def test_wrong_array_class_is_rejected(self):
        memory = self._memory()
        array = 0x200000
        self._make_array(memory, array, 0x400008, (0x500000,))
        view = parse_character_array(
            array, expected_array_class=0x400000,
            known_character_instances=(0x500000,), read_memory=self._reader(memory),
        )
        self.assertIsNone(view)

    def test_unrelated_array_elements_are_not_reported_as_game_characters(self):
        memory = self._memory()
        array = 0x200000
        self._make_array(memory, array, 0x400000, (0x500000, 0x600000))
        view = parse_character_array(
            array, expected_array_class=0x400000,
            known_character_instances=(0x500000,), read_memory=self._reader(memory),
        )
        self.assertIsNotNone(view)
        self.assertEqual(view.members, (0x500000,))

    def test_empty_or_unmatched_array_is_not_mistaken_for_active_roster(self):
        memory = self._memory()
        array = 0x200000
        self._make_array(memory, array, 0x400000, (0x600000,))
        view = parse_character_array(
            array, expected_array_class=0x400000,
            known_character_instances=(0x500000,), read_memory=self._reader(memory),
        )
        self.assertIsNone(view)


if __name__ == "__main__":
    unittest.main()
