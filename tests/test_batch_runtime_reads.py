import struct
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from aims_orbit_next.external_snapshot import DynamicGetterReader, ValueField, Vec3  # noqa: E402
from aims_orbit_next.game_runtime import DriverBackedRuntimeSession  # noqa: E402
from aims_orbit_next.shared_runtime_channel import RuntimeChannelError  # noqa: E402


class FakeChannel:
    def __init__(self, memory, fail_batch_address=None):
        self.memory = memory
        self.fail_batch_address = fail_batch_address
        self.batch_calls = []
        self.single_calls = []

    def read_batch(self, ranges):
        self.batch_calls.append(tuple(ranges))
        if self.fail_batch_address is not None and any(a == self.fail_batch_address for a, _ in ranges):
            raise RuntimeChannelError("synthetic unreadable range")
        return [self.memory[a][:n] for a, n in ranges]

    def read_address(self, address, length):
        self.single_calls.append((address, length))
        value = self.memory.get(address)
        if address == self.fail_batch_address or value is None or len(value) < length:
            raise RuntimeChannelError("synthetic unreadable range")
        return value[:length]


class MemoryWithBatch:
    def __init__(self):
        self.memory = {}
        self.batch_calls = 0

    def put(self, address, data):
        self.memory[address] = bytes(data)

    def read(self, address, length):
        value = self.memory.get(address)
        if value is None or len(value) < length:
            raise KeyError(hex(address))
        return value[:length]

    def read_many(self, ranges):
        self.batch_calls += 1
        rows = []
        for address, length in ranges:
            try:
                rows.append(self.read(address, length))
            except Exception:
                rows.append(None)
        return rows


class DriverReadBatchTests(unittest.TestCase):
    def make_session(self, channel):
        session = DriverBackedRuntimeSession.__new__(DriverBackedRuntimeSession)
        session._closed = False
        session.channel = channel
        return session

    def test_read_many_groups_ranges_into_128_item_batches(self):
        memory = {0x10000 + i * 8: struct.pack("<Q", i) for i in range(260)}
        channel = FakeChannel(memory)
        session = self.make_session(channel)
        ranges = [(address, 8) for address in memory]
        values = session.read_many(ranges)
        self.assertEqual(len(values), 260)
        self.assertEqual(len(channel.batch_calls), 3)
        self.assertEqual([len(row) for row in channel.batch_calls], [128, 128, 4])
        self.assertEqual(channel.single_calls, [])
        self.assertEqual(struct.unpack("<Q", values[-1])[0], 259)

    def test_failed_batch_falls_back_per_range_without_losing_valid_rows(self):
        memory = {
            0x10000: struct.pack("<Q", 1),
            0x10008: struct.pack("<Q", 2),
            0x10010: struct.pack("<Q", 3),
        }
        channel = FakeChannel(memory, fail_batch_address=0x10008)
        session = self.make_session(channel)
        values = session.read_many([(0x10000, 8), (0x10008, 8), (0x10010, 8)])
        self.assertEqual(struct.unpack("<Q", values[0])[0], 1)
        self.assertIsNone(values[1])
        self.assertEqual(struct.unpack("<Q", values[2])[0], 3)
        self.assertEqual(len(channel.single_calls), 3)

    def test_read_many_rejects_ranges_larger_than_driver_limit(self):
        session = self.make_session(FakeChannel({}))
        with self.assertRaises(ValueError):
            session.read_many([(0x10000, 4097)])


class GetterBatchTests(unittest.TestCase):
    def test_vector_many_uses_single_batch_provider(self):
        memory = MemoryWithBatch()
        owners = (0x20000, 0x20008, 0x20010)
        for owner, vector in zip(owners, ((1.0, 2.0, 3.0), (4.0, 5.0, 6.0), (7.0, 8.0, 9.0))):
            memory.put(owner + 0x30, struct.pack("<fff", *vector))
        inspector = SimpleNamespace()
        reader = DynamicGetterReader(inspector, memory.read)
        field = ValueField("Test.get_Position", 0x30, "rcx", "float32x3", 3, 3, 1.0, 12)
        result = reader.read_vector_many(owners, field)
        self.assertEqual(memory.batch_calls, 1)
        self.assertEqual(result[owners[1]], Vec3(4.0, 5.0, 6.0))

    def test_scalar_many_preserves_partial_failures(self):
        memory = MemoryWithBatch()
        owners = (0x30000, 0x30008, 0x30010)
        memory.put(owners[0] + 0x18, struct.pack("<f", 12.5))
        memory.put(owners[2] + 0x18, struct.pack("<f", 87.0))
        reader = DynamicGetterReader(SimpleNamespace(), memory.read)
        field = ValueField("Test.get_Health", 0x18, "rcx", "float32", 2, 3, 2 / 3, 4)
        result = reader.read_scalar_many(owners, field, kind="float")
        self.assertEqual(result, {owners[0]: 12.5, owners[2]: 87.0})


if __name__ == "__main__":
    unittest.main(verbosity=2)
