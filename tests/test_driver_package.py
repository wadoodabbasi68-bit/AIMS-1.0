from __future__ import annotations
import hashlib
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class DriverPackageTests(unittest.TestCase):
    def test_driver_preflight_passes(self):
        result = subprocess.run([sys.executable, str(ROOT / "tools/verify_driver_package.py")],
                                cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_header_contains_shared_channel_pointer_alias(self):
        header = (ROOT / "driver/runtime/include/AimsOrbitRuntimeProtocol.h").read_text(encoding="utf-8")
        self.assertIn("} AIMS_RUNTIME_SHARED_CHANNEL, *PAIMS_RUNTIME_SHARED_CHANNEL;", header)

    def test_source_defines_kernel_types_before_header(self):
        source = (ROOT / "driver/runtime/AimsOrbitGameRuntime.c").read_text(encoding="utf-8")
        self.assertLess(source.index("#define AIMS_RUNTIME_KERNEL_TYPES 1"),
                        source.index('#include "include/AimsOrbitRuntimeProtocol.h"'))

    def test_project_disables_implicit_signing(self):
        project = (ROOT / "driver/runtime/AimsOrbitGameRuntime.vcxproj").read_text(encoding="utf-8")
        self.assertIn("<SignMode>Off</SignMode>", project)

    def test_protocol_is_bounded_and_versioned(self):
        header = (ROOT / "driver/runtime/include/AimsOrbitRuntimeProtocol.h").read_text(encoding="utf-8")
        self.assertIn("#define AIMS_RUNTIME_CHANNEL_VERSION     2UL", header)
        self.assertIn("#define AIMS_RUNTIME_MAX_READS           128UL", header)
        self.assertIn("#define AIMS_RUNTIME_DATA_CAPACITY       65536UL", header)

    def test_github_workflow_uses_separate_sha256_test_sign_step(self):
        workflow = (ROOT / ".github/workflows/build-driver.yml").read_text(encoding="utf-8")
        self.assertIn("/p:SignMode=Off", workflow)
        self.assertIn("/fd SHA256", workflow)
        self.assertIn("AimsOrbitGameRuntime-TestSigning.cer", workflow)
        self.assertIn("AIMS-ORBIT-GameRuntime-x64-Release", workflow)


if __name__ == "__main__":
    unittest.main(verbosity=2)
