# AIMS ORBIT v1.3.1 — Windows Runtime Build & First Test

This package builds the **AIMS ORBIT Game Runtime** driver and runs the existing Python Studio. The runtime driver is `AimsOrbitGameRuntime.sys`; `AimsOrbitMonitor.sys` is a separate legacy component and is not required for the GameAssembly reader.

## 1. Windows build tools

Use a Windows x64 machine or disposable test VM with:

- Visual Studio 2026 and the **Desktop development with C++** workload.
- x64 MSVC build tools and the matching Windows SDK.
- WDK **10.0.28000.2526**, matching the package versions pinned in `packages.config` and `Directory.Build.props`.
- Python 3.10 or newer.

Microsoft's WDK download guidance pairs WDK 28000.2526 with Visual Studio 2026. The older WDK 26100.6584 is the Visual Studio 2022 toolchain; do not mix it with this project's pinned 28000 package references.

## 2. Extract and validate

Extract the ZIP to a short path, for example `C:\AIMS_ORBIT\v1.3.1`. Keep the project folders together; paths are relative to the project root.

Run:

```bat
setup.bat
py -3 -m unittest discover -s tests -v
```

`setup.bat` creates `.venv` and checks the dump/index. The full test command validates Python logic, protocol layout and source contracts; it does not compile or load the kernel driver.

## 3. Build the Game Runtime driver

Open **Developer PowerShell for Visual Studio 2026 (x64)**, change to the project root, and run:

```powershell
.\build_game_runtime.ps1 -Configuration Release -Platform x64
```

The script builds `driver\runtime\AimsOrbitGameRuntime.vcxproj` with `/p:SignMode=Off`, checks that the output exists, and prints its SHA-256. A local build is **unsigned**; the GitHub workflow performs a separate SHA-256 test-signing step and supplies the matching public certificate.

Expected output:

`bin\runtime\Release\AimsOrbitGameRuntime.sys`

The generic aliases `build_driver.ps1` and `build_windows.ps1` now route to this Game Runtime build. `build_windows.ps1 -SkipDriver` performs the runtime source/package checks without invoking MSBuild.

## 4. Load order

Use your existing driver-loading workflow to load this exact file:

`bin\runtime\Release\AimsOrbitGameRuntime.sys`

AIMS ORBIT does not include or invoke a mapper. The driver must be loaded **before** `robrun.exe` loads `GameAssembly.dll`, because the driver records the image-load notification and does not retroactively enumerate modules. Start or restart the game after the driver is loaded.

The driver creates `\Device\AimsOrbitGameRuntime` and the user-mode path `\.\AimsOrbitGameRuntime`. The device ACL grants access to SYSTEM and local Administrators, so run Studio elevated.

## 5. Automatic first-run flow

After the driver is loaded:

1. Start AIMS ORBIT with `run_aim_studio.bat` (Run as administrator).
2. Studio automatically connects to `\.\AimsOrbitGameRuntime` and waits for **`robrun.exe` with `GameAssembly.dll`**.
3. When both are found, Studio validates process identity and the driver-observed module tuple, then attaches.
4. Studio validates the supplied dump's TypeInfo anchors and resolves the AIMS root, camera and active-character roster chain.
5. When the camera and roster are valid, Studio starts the saved external aim/telemetry profile and ESP overlay.

No manual Connect, Wait, Attach, Probe or Start action is required for the normal flow. The Live Game tab retains manual diagnostic controls. If the root chain is not ready yet, Studio retries automatically while the process remains attached.

The first-run profile currently enables ESP and aim assist. Aim input is gated by the selected game window being foreground and the configured activation key (default: hold **Mouse1**). Profiles and switches remain editable in the application.

## 6. Dump and ABI validation

The source of truth is `data/dumps/AllDumpedRVA.txt` and `data/dumps/TYPEINFO_DUMP.txt`. The curated catalog audit reports **285/285 method RVAs** and **21/21 TypeInfo anchors** matching the supplied dump values and source lines. These are method RVAs and TypeInfo anchors, not universal instance-field offsets; runtime field relationships are validated against the loaded module and live class pointers.

The driver and Python client use shared-memory **ABI v2**: 128 read ranges per batch, a 4096-byte maximum per range, and a 64 KiB batch ceiling. The data plane is bounded and read-only.

## 7. Verification status

Verified in the available build environment:

- Python source compiles.
- The automated test suite passes.
- Dump catalog audit passes (285/285 methods; 21/21 TypeInfo anchors).
- Driver/client ABI sizes match the protocol assertions.

Not verified here:

- A real MSBuild/WDK `.sys` compilation.
- Driver loading on Windows.
- Live attachment to `robrun.exe`.
- Live camera/roster/bone validation or in-game feature behavior.

Those last checks require the Windows test machine and the target game build that matches the supplied dumps. A successful source/test audit is not proof of a successful live driver session.

## Troubleshooting

- **`msbuild.exe` not found:** use Developer PowerShell for Visual Studio 2026, not a plain PowerShell window.
- **WDK platform toolset missing:** install the WDK component for Visual Studio 2026 and the x64 SDK/WDK package versions pinned by this tree.
- **No `.sys` output:** inspect the first MSBuild error; confirm `Release|x64` and that `bin\runtime\Release\AimsOrbitGameRuntime.sys` is created.
- **Runtime device cannot open:** confirm the correct driver initialized, the DOS symbolic link exists, and Studio is elevated.
- **No `robrun.exe` candidate:** check Task Manager's exact process name and confirm `GameAssembly.dll` is loaded in that process. Restart the game after loading the driver.
- **Attach validation fails:** check that the driver observed the same PID, process creation time, GameAssembly base and image size as the user-mode discovery result.
- **Root chain remains incomplete:** compare the loaded GameAssembly build/hash with the supplied dumps. The dump catalog is build-specific.
- **ESP is empty / aim does not move:** review `reports\live_game_last_report.txt`, ensure a validated camera and roster exist, check team/target gates, and confirm foreground-window plus activation-key conditions.
