# AIMS ORBIT Game Runtime Driver — GitHub Build Repository

This repository builds **only** `AimsOrbitGameRuntime.sys` for x64 Windows using the pinned WDK/SDK NuGet packages.

It is intentionally separate from the AIMS ORBIT Studio application. It does not contain the Studio UI, aim/ESP application code, game dumps, the legacy monitor driver, or a driver mapper. The Studio application is supplied in a separate archive.

## Contents

- `driver/runtime/AimsOrbitGameRuntime.c` — WDM runtime driver source
- `driver/runtime/include/AimsOrbitRuntimeProtocol.h` — shared-channel ABI (protocol v2)
- `driver/runtime/AimsOrbitGameRuntime.vcxproj` — x64 WDM project
- `packages.config` and `Directory.Build.props` — pinned WDK/SDK packages
- `.github/workflows/build-driver.yml` — GitHub Actions build and test-sign pipeline
- `tools/verify_driver_package.py` — repository/source preflight

## Build through GitHub Actions

1. Create a **private** GitHub repository.
2. Extract this archive and upload its contents directly to the repository root. The `.github` folder must be at the root.
3. Commit and push to `main`.
4. Open **Actions** and run **Build AIMS ORBIT Game Runtime Driver**.
5. Wait for the workflow to finish. Download the artifact named `AIMS-ORBIT-GameRuntime-x64-Release`.

The artifact contains the `.sys`, its matching public test certificate, a build report and the PDB when emitted.

## Local build

Use Visual Studio Developer PowerShell with the matching x64 WDK installed:

```powershell
.\build_game_runtime.ps1 -Configuration Release -Platform x64
```

Expected output: `bin\runtime\Release\AimsOrbitGameRuntime.sys`.

## Signing note

GitHub Actions creates a fresh **test-signing** certificate for each run, signs the driver with SHA-256, verifies the embedded signature using SignTool's test-signature procedure, and exports the public `.cer`. The certificate is not a production Microsoft signature. Keep the `.sys` and `.cer` from the same workflow run. Windows test machines must trust that certificate and have the appropriate driver test-signing configuration. Do not treat a green CI build as proof of live driver/game compatibility.

## Driver/app order

The driver must be loaded before `GameAssembly.dll` is loaded in `robrun.exe`, because the driver observes image-load events. If the game is already running, restart it after loading the driver. Then start the separate Studio application.

The driver build has not been executed in this environment; the GitHub Actions run is the authoritative WDK compile/sign result.
