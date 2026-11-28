#!/usr/bin/env python3
"""Fail-fast static preflight for the standalone AIMS ORBIT runtime-driver repo."""
from __future__ import annotations
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT_NS = {"m": "http://schemas.microsoft.com/developer/msbuild/2003"}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"FAIL: {message}")


def main() -> int:
    required = [
        ".github/workflows/build-driver.yml",
        "Directory.Build.props", "packages.config", "build_game_runtime.ps1",
        "driver/runtime/AimsOrbitGameRuntime.c",
        "driver/runtime/AimsOrbitGameRuntime.vcxproj",
        "driver/runtime/include/AimsOrbitRuntimeProtocol.h",
    ]
    for item in required:
        require((ROOT / item).is_file(), f"Required driver build file is missing: {item}")

    source = (ROOT / "driver/runtime/AimsOrbitGameRuntime.c").read_text(encoding="utf-8")
    header_path = ROOT / "driver/runtime/include/AimsOrbitRuntimeProtocol.h"
    header = header_path.read_text(encoding="utf-8")
    macro_pos = source.find("#define AIMS_RUNTIME_KERNEL_TYPES 1")
    include_pos = source.find('#include "include/AimsOrbitRuntimeProtocol.h"')
    require(0 <= macro_pos < include_pos, "Kernel-types marker must be defined before the protocol header include")
    require("} AIMS_RUNTIME_SHARED_CHANNEL, *PAIMS_RUNTIME_SHARED_CHANNEL;" in header,
            "Protocol header is missing PAIMS_RUNTIME_SHARED_CHANNEL typedef")
    require("#define AIMS_RUNTIME_CHANNEL_VERSION     2UL" in header,
            "Expected shared-channel protocol v2")
    require("#define AIMS_RUNTIME_MAX_READS           128UL" in header,
            "Expected bounded 128-range request limit")
    require("AIMS_RUNTIME_DATA_CAPACITY       65536UL" in header,
            "Expected bounded 64 KiB shared data capacity")
    require("MmCopyMemory" in source, "Bounded read path is missing MmCopyMemory")
    require("MmCopyVirtualMemory" not in source and "ZwWriteVirtualMemory" not in source,
            "Unexpected write-capable process-memory primitive found in runtime driver")

    project = ET.parse(ROOT / "driver/runtime/AimsOrbitGameRuntime.vcxproj").getroot()
    text = (ROOT / "driver/runtime/AimsOrbitGameRuntime.vcxproj").read_text(encoding="utf-8")
    require("WindowsKernelModeDriver10.0" in text and "<DriverType>WDM</DriverType>" in text,
            "Project is not configured as a WDM driver")
    require("<SignMode>Off</SignMode>" in text,
            "MSBuild must disable implicit WDK signing; CI signs explicitly")
    require("<FileDigestAlgorithm>sha256</FileDigestAlgorithm>" in text,
            "Project must select SHA-256 as the driver signing digest")
    compile_items = [e.attrib.get("Include", "") for e in project.findall(".//m:ClCompile", PROJECT_NS)]
    require("AimsOrbitGameRuntime.c" in compile_items, "WDM project does not compile AimsOrbitGameRuntime.c")

    packages = ET.parse(ROOT / "packages.config").getroot()
    package_ids = {p.attrib.get("id") for p in packages.findall("package")}
    require("Microsoft.Windows.WDK.x64" in package_ids, "Pinned WDK NuGet package is missing")
    require("Microsoft.Windows.SDK.CPP.x64" in package_ids, "Pinned x64 SDK NuGet package is missing")

    workflow = (ROOT / ".github/workflows/build-driver.yml").read_text(encoding="utf-8")
    for token in ("/p:SignMode=Off", "/fd SHA256", "AimsOrbitGameRuntime.sys",
                  "AimsOrbitGameRuntime-TestSigning.cer", "signtool", "upload-artifact"):
        require(token.lower() in workflow.lower(), f"GitHub workflow is missing required build/sign step: {token}")
    match = __import__("re").search(r"-match '([^']*signtool[^']*)'", workflow)
    require(match is not None, "Workflow does not locate the Windows SDK SignTool executable")
    pattern = match.group(1)
    require(__import__("re").search(pattern, r"C:\Program Files (x86)\Windows Kits\10\bin\10.0.28000.0\x64\signtool.exe") is not None,
            "SignTool path filter does not match a normal Windows SDK path")
    print("PASS: standalone driver repository preflight")
    print(f"PASS: protocol header SHA-256 {__import__('hashlib').sha256(header_path.read_bytes()).hexdigest()}")
    print("PASS: WDM project, pinned packages, bounded read-only contract, and CI sign steps")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
