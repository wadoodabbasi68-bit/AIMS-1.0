import unittest
import sys
import ctypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from aims_orbit_next.kernel_monitor import (
    IOCTL_GET_EVENTS, IOCTL_QUERY_STATUS, IOCTL_SET_POLICY, IOCTL_SET_TARGET_PID,
    POLICY_VALID_MASK, _Batch, _Event, _SetPolicy, _SetTargetPid, _Status, ctl_code,
)


class KernelMonitorContractTests(unittest.TestCase):
    def test_ioctl_values_match_shared_header(self):
        self.assertEqual(IOCTL_QUERY_STATUS, ctl_code(0x800, 1))
        self.assertEqual(IOCTL_SET_TARGET_PID, ctl_code(0x801, 2))
        self.assertEqual(IOCTL_GET_EVENTS, ctl_code(0x802, 1))
        self.assertEqual(IOCTL_SET_POLICY, ctl_code(0x803, 2))
        self.assertEqual(len({IOCTL_QUERY_STATUS, IOCTL_SET_TARGET_PID,
                              IOCTL_GET_EVENTS, IOCTL_SET_POLICY}), 4)

    def test_x64_wire_layout_sizes(self):
        self.assertEqual(ctypes.sizeof(_Status), 48)
        self.assertEqual(_Status.target_create_time.offset, 32)
        self.assertEqual(_Status.last_sequence.offset, 40)
        self.assertEqual(ctypes.sizeof(_SetTargetPid), 16)
        self.assertEqual(_SetTargetPid.expected_create_time.offset, 8)
        self.assertEqual(ctypes.sizeof(_SetPolicy), 8)
        self.assertEqual(ctypes.sizeof(_Event), 592)
        self.assertEqual(_Event.image_base.offset, 16)
        self.assertEqual(_Event.event_type.offset, 32)
        self.assertEqual(_Event.source_process_id.offset, 48)
        self.assertEqual(_Event.final_desired_access.offset, 56)
        self.assertEqual(_Event.image_name.offset, 68)
        self.assertEqual(_Batch.events.offset, 8)
        self.assertEqual(ctypes.sizeof(_Batch), 8 + 16 * 592)

    def test_policy_bitmask_is_four_supported_flags(self):
        self.assertEqual(POLICY_VALID_MASK, 0xF)
        self.assertEqual(POLICY_VALID_MASK & ~0xF, 0)

    def test_wire_schema_matches_driver_header(self):
        header = (ROOT / "driver" / "include" / "AimsOrbitIoctl.h").read_text(encoding="utf-8")
        self.assertIn("AIMS_DRIVER_VERSION 0x00030000UL", header)
        self.assertIn("IOCTL_AIMS_SET_POLICY", header)
        self.assertIn("AIMS_POLICY_PROTECT_PROCESS_HANDLES", header)
        self.assertIn("AimsEventProcessHandle = 6", header)
        self.assertIn("unsigned long long ImageBase", header)
        self.assertIn("unsigned long long ExpectedCreateTime", header)


if __name__ == "__main__":
    unittest.main()
