from __future__ import annotations

import os
import struct
import tempfile
import unittest
from pathlib import Path

from aims_orbit_next.runtime_discovery import (
    ProcessInfo,
    RuntimeDiscoveryError,
    fingerprint_file,
    format_address,
    identity_matches,
    enumerate_processes,
)


class RuntimeDiscoveryTests(unittest.TestCase):
    def test_pid_reuse_is_rejected_when_creation_time_is_known(self):
        a = ProcessInfo(123, "game.exe", r"C:\Games\game.exe", "x64", 100)
        b = ProcessInfo(123, "game.exe", r"C:\Games\game.exe", "x64", 200)
        self.assertFalse(identity_matches(a, b))

    def test_same_process_identity_matches(self):
        a = ProcessInfo(123, "game.exe", r"C:\Games\game.exe", "x64", 100)
        b = ProcessInfo(123, "GAME.EXE", r"C:\Games\game.exe", "x64", 100)
        self.assertTrue(identity_matches(a, b))

    def test_path_fallback_is_case_insensitive(self):
        a = ProcessInfo(123, "game.exe", r"C:\Games\game.exe", "x64", None)
        b = ProcessInfo(123, "game.exe", r"c:\games\GAME.exe", "x64", None)
        self.assertTrue(identity_matches(a, b))

    def test_format_address_is_fixed_width(self):
        self.assertEqual(format_address(0x1234), "0x0000000000001234")

    def test_pe_fingerprint_records_hash_machine_and_timestamp(self):
        image = bytearray(512)
        image[:2] = b"MZ"
        struct.pack_into("<I", image, 0x3C, 0x80)
        image[0x80:0x84] = b"PE\0\0"
        struct.pack_into("<HI", image, 0x84, 0x8664, 0x12345678)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.dll"
            path.write_bytes(image)
            result = fingerprint_file(path)
        self.assertEqual(result.size, len(image))
        self.assertEqual(result.pe_machine, 0x8664)
        self.assertEqual(result.pe_timestamp, 0x12345678)
        self.assertEqual(len(result.sha256), 64)

    @unittest.skipUnless(os.name != "nt", "Windows API guard is tested on non-Windows hosts")
    def test_process_enumeration_reports_non_windows_environment(self):
        with self.assertRaises(RuntimeDiscoveryError):
            enumerate_processes()


if __name__ == "__main__":
    unittest.main()
