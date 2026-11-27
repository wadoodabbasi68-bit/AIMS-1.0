import struct
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from aims_orbit_next.dictionary_introspection import (  # noqa: E402
    discover_dictionary_entries, refresh_dictionary_entries,
)
from aims_orbit_next.external_snapshot import (  # noqa: E402
    ExternalSnapshotSampler, ScreenViewport, SkeletonLayout, SkeletonLayoutResolver, Vec3,
)


class SparseMemory:
    def __init__(self):
        self.regions = []
        self.batch_calls = []

    def put(self, address, data):
        self.regions.append((int(address), bytearray(data)))

    def write(self, address, data):
        address = int(address)
        for base, region in self.regions:
            offset = address - base
            if 0 <= offset <= len(region) - len(data):
                region[offset:offset + len(data)] = data
                return
        raise KeyError(hex(address))

    def read(self, address, size):
        address, size = int(address), int(size)
        for base, region in self.regions:
            offset = address - base
            if 0 <= offset <= len(region) - size:
                return bytes(region[offset:offset + size])
        raise KeyError((hex(address), size))

    def read_many(self, ranges):
        ranges = tuple((int(address), int(size)) for address, size in ranges)
        self.batch_calls.append(ranges)
        rows = []
        for address, size in ranges:
            try:
                rows.append(self.read(address, size))
            except Exception:
                rows.append(None)
        return rows


def make_entry_array(memory, address, array_class, entries, capacity=8, stride=0x18, value_offset=0x10):
    header = struct.pack("<QQQ", array_class, 0, capacity) + bytes(8)
    memory.put(address, header)
    payload = bytearray(capacity * stride)
    for i, pointer in enumerate(entries):
        struct.pack_into("<ii", payload, i * stride, i + 1, -1)
        struct.pack_into("<Q", payload, i * stride + value_offset, pointer)
    for i in range(len(entries), capacity):
        struct.pack_into("<ii", payload, i * stride, -1, -1)
    memory.put(address + 0x20, payload)


class DictionaryRefreshTests(unittest.TestCase):
    def setUp(self):
        self.memory = SparseMemory()
        self.dictionary = 0x100000
        self.field = 0x28
        self.array_class = 0x700000
        self.character_class = 0x710000
        self.characters = (0x500000, 0x510000, 0x520000)
        self.memory.put(self.dictionary, bytes(0x180))
        for pointer in self.characters:
            self.memory.put(pointer, struct.pack("<Q", self.character_class) + bytes(0x38))
        self.old_array = 0x200000
        make_entry_array(self.memory, self.old_array, self.array_class, self.characters[:2])
        self.memory.write(self.dictionary + self.field, struct.pack("<Q", self.old_array))

    def test_discovery_records_array_class_and_refreshes_reallocated_entries(self):
        views = discover_dictionary_entries(
            self.dictionary,
            known_character_instances=self.characters[:2],
            read_memory=self.memory.read,
            minimum_support=2,
        )
        self.assertTrue(views)
        view = views[0]
        self.assertEqual(view.entries_array_class, self.array_class)
        self.assertEqual(set(view.members), set(self.characters[:2]))

        new_array = 0x220000
        make_entry_array(self.memory, new_array, self.array_class, self.characters)
        self.memory.write(self.dictionary + self.field, struct.pack("<Q", new_array))
        refreshed = refresh_dictionary_entries(
            view, character_class=self.character_class, read_memory=self.memory.read,
        )
        self.assertEqual(set(refreshed or ()), set(self.characters))

    def test_refresh_rejects_retyped_backing_array(self):
        views = discover_dictionary_entries(
            self.dictionary,
            known_character_instances=self.characters[:2],
            read_memory=self.memory.read,
            minimum_support=2,
        )
        view = views[0]
        new_array = 0x230000
        make_entry_array(self.memory, new_array, self.array_class + 8, self.characters)
        self.memory.write(self.dictionary + self.field, struct.pack("<Q", new_array))
        self.assertIsNone(refresh_dictionary_entries(
            view, character_class=self.character_class, read_memory=self.memory.read,
        ))

    def test_sampler_uses_dictionary_refresh_and_clears_stale_roster_on_failure(self):
        views = discover_dictionary_entries(
            self.dictionary,
            known_character_instances=self.characters[:2],
            read_memory=self.memory.read,
            minimum_support=2,
        )
        sampler = ExternalSnapshotSampler.__new__(ExternalSnapshotSampler)
        sampler.session = SimpleNamespace(read_address=self.memory.read)
        sampler._character_class = self.character_class
        sampler._character_array_class = None
        sampler._roster_views = ()
        sampler._dictionary_views = tuple(views)
        sampler.active_characters = tuple(self.characters[:2])

        new_array = 0x240000
        make_entry_array(self.memory, new_array, self.array_class, self.characters[1:])
        self.memory.write(self.dictionary + self.field, struct.pack("<Q", new_array))
        self.assertEqual(set(sampler.refresh_roster()), set(self.characters[1:]))

        self.memory.write(self.dictionary + self.field, struct.pack("<Q", 0x7))
        self.assertEqual(sampler.refresh_roster(), ())


class SkeletonPoseRefreshTests(unittest.TestCase):
    class Inspector:
        anchors = (SimpleNamespace(symbol="float[]_TypeInfo"),)

        @staticmethod
        def probe_anchor(_anchor):
            return SimpleNamespace(class_name_verified=True, class_pointer=0x770000)

    def setUp(self):
        self.memory = SparseMemory()
        self.skeleton = 0x300000
        self.data_field = 0x48
        self.array_class = 0x770000
        self.memory.put(self.skeleton, bytes(0x100))
        layout = SkeletonLayout(
            skeleton_object=self.skeleton, config_object=0x310000,
            data_array=0x320000, count=4, stride=9,
            quaternion_index=0, length_index=4,
            group_indices=(3, 2, 1, 0), config_field_offset=0x30,
            data_field_offset=self.data_field, data_array_length=36,
        )
        self.layout = layout
        self.resolver = SkeletonLayoutResolver(self.Inspector(), self.memory.read)

    def _array(self, address, step, array_class=None):
        count, stride = 4, 9
        self.memory.put(address, struct.pack("<QQQ", array_class or self.array_class, 0, count * stride) + bytes(8))
        values = [0.0] * (count * stride)
        for i in range(count):
            base = i * stride
            values[base:base + 4] = [0.0, 0.0, 0.0, 1.0]
            values[base + 4] = step
        self.memory.put(address + 0x20, struct.pack("<" + "f" * len(values), *values))

    def test_pose_reader_rereads_replaced_array_pointer(self):
        first, second = 0x330000, 0x340000
        self._array(first, 0.1)
        self._array(second, 0.2)
        self.memory.write(self.skeleton + self.data_field, struct.pack("<Q", first))
        points_a = self.resolver.read_points(self.layout, Vec3(0, 0, 0), 0.0)
        self.assertIsNotNone(points_a)
        self.memory.write(self.skeleton + self.data_field, struct.pack("<Q", second))
        points_b = self.resolver.read_points(self.layout, Vec3(0, 0, 0), 0.0)
        self.assertIsNotNone(points_b)
        self.assertGreater(points_b[-1].y, points_a[-1].y)

    def test_pose_reader_rejects_wrong_array_class(self):
        wrong = 0x350000
        self._array(wrong, 0.2, array_class=self.array_class + 8)
        self.memory.write(self.skeleton + self.data_field, struct.pack("<Q", wrong))
        self.assertIsNone(self.resolver.read_points(self.layout, Vec3(0, 0, 0), 0.0))

    def test_pose_reader_batches_pointers_headers_and_pose_arrays(self):
        first, second = 0x360000, 0x370000
        self._array(first, 0.1)
        self._array(second, 0.2)
        other_skeleton = 0x380000
        self.memory.put(other_skeleton, bytes(0x100))
        self.memory.write(self.skeleton + self.data_field, struct.pack("<Q", first))
        self.memory.write(other_skeleton + self.data_field, struct.pack("<Q", second))
        other_layout = SkeletonLayout(
            skeleton_object=other_skeleton, config_object=self.layout.config_object,
            data_array=second, count=self.layout.count, stride=self.layout.stride,
            quaternion_index=self.layout.quaternion_index, length_index=self.layout.length_index,
            group_indices=self.layout.group_indices, config_field_offset=self.layout.config_field_offset,
            data_field_offset=self.layout.data_field_offset, data_array_length=self.layout.data_array_length,
            root_index=self.layout.root_index, head2_index=self.layout.head2_index, legs_index=self.layout.legs_index,
        )
        self.memory.batch_calls.clear()
        result = self.resolver.read_points_many((
            (self.layout, Vec3(0, 0, 0), 0.0),
            (other_layout, Vec3(1, 0, 0), 0.0),
        ))
        self.assertEqual(len(result), 2)
        self.assertIsNotNone(result[0])
        self.assertIsNotNone(result[1])
        self.assertEqual([len(batch) for batch in self.memory.batch_calls], [2, 2, 2])


if __name__ == "__main__":
    unittest.main(verbosity=2)
