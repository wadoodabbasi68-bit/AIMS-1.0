# AIMS ORBIT v1.3.1 — Windows Runtime Test Checkpoint

**Date:** 2026-11-28  
**Baseline:** User-supplied AIMS ORBIT v1.3.1 source tree  
**Primary component:** `AimsOrbitGameRuntime.sys` + Python Studio  
**Status:** Latest source review and portable tests pass; Windows WDK build and live game test remain pending.

## Scope

- Preserve AIMS ORBIT v1.3.1 as the current baseline.
- Use RRTool only as architectural reference; do not transplant its loader/mapper or concealment code.
- The separately supplied Sharedmem Driver is not part of this package.
- Keep the historical `AimsOrbitMonitor.sys` component separate; the current GameAssembly path uses `AimsOrbitGameRuntime.sys`.

## Changes in this checkpoint

1. The driver now tracks `robrun.exe` at process creation and accepts `GameAssembly.dll` image notifications only from that process. It clears the process/module references on process exit.
2. Studio starts its automatic pipeline on launch: connect to `\\.\AimsOrbitGameRuntime`, wait for `robrun.exe` + `GameAssembly.dll`, validate process/module identity, attach, resolve dump-derived TypeInfo/root/camera/roster links, then start the saved aim/ESP telemetry profile when the required links are valid.
3. Process discovery can filter by exact executable filename, case-insensitively.
4. First-run feature settings enable ESP and aim assist. Aim input remains gated by the configured activation key (default: hold Mouse1) and foreground-window check.
5. `build_driver.ps1` and `build_windows.ps1` route to `build_game_runtime.ps1`; the runtime build script verifies the `.sys` output and reports its SHA-256.
6. Build and first-run documentation now describe the automated `robrun.exe` path and the pinned VS 2026 / WDK 10.0.28000.2526 toolchain. The old monitor UI is labelled separately as Legacy Monitor.
7. Protocol/client documentation corrected to ABI v2's 128-read batch limit.

## Validation performed

- `python -m compileall -q src tools python` — passed.
- `python -m unittest discover -s tests -v` — **165 tests passed**.
- `python tools/audit_dump_offsets.py` — passed; dump hashes match the catalog, **285/285 method RVAs** and **21/21 TypeInfo anchors** match the supplied raw dumps.
- Shared-memory ABI x64 sizes are asserted by the tests and WDK source: registration 32 B, request 2,096 B, response 66,616 B, channel 68,720 B.

## Windows-only validation still required

This environment is Linux and has no MSBuild/WDK toolchain. No compiled `AimsOrbitGameRuntime.sys` is included, and no Windows load or live `robrun.exe` session is claimed.

On Windows x64 with Visual Studio 2026 and the matching WDK/SDK package set, run:

```powershell
.\build_game_runtime.ps1 -Configuration Release -Platform x64
```

Expected driver output:

`bin\runtime\Release\AimsOrbitGameRuntime.sys`

Then load that driver using the user's existing driver-loading workflow **before starting/restarting `robrun.exe`**. Launch `run_aim_studio.bat` elevated. Studio should connect and wait automatically; the Live Game tab retains manual diagnostic controls.

## Remaining validation

- WDK compile and compiler warnings.
- Actual driver load and device-open test on Windows.
- Kernel process/image callback observes the correct `robrun.exe` instance.
- Driver attach tuple matches the user-mode process/module identity.
- Live TypeInfo/root/camera/roster resolution against the matching game build.
- Live telemetry, ESP overlay and aim-input behavior.


## Latest review patch — 2026-11-28

See `PATCH_NOTES_2026-11-28.md` for details. This patch adds a kernel-owned snapshot of user-writable runtime requests before validation/read, closes the robrun/GameAssembly callback ordering race, fixes 64-bit ESP overlay window API declarations and PID rebinding, and restarts automatic attachment after unexpected runtime failure. The current dump audit again passes at 285/285 method RVAs and 21/21 TypeInfo anchors.

## Follow-up: GitHub signing failure report (2026-11-28)

A later Windows Actions run showed that MSBuild successfully compiled `AimsOrbitGameRuntime.sys`, then failed in `SIGNTASK` because the selected signing path did not specify a file digest algorithm (`/fd`). The earlier `SignMode=Off` value was in the wrong MSBuild XML location and therefore did not reliably disable implicit WDK signing.

The follow-up source package corrects this by moving `SignMode=Off` to a project `PropertyGroup`, explicitly setting `FileDigestAlgorithm=sha256`, and passing `/p:SignMode=Off` on the compile command. GitHub Actions then signs in a separate step with `/fd SHA256`, exports the matching public test certificate, and verifies the embedded signature. The updated workflow has been statically reviewed and the local Python test suite passes; it has **not** yet been executed on a Windows WDK runner. The next Actions run is the required confirmation.


## Final full-source audit additions

The final audit also serialized shared-channel close with in-flight requests and added a SHA-256 manifest generator/verifier. The checked manifest now covers 99 project files and is verified in local tests and GitHub Actions. The current portable regression suite passes **165 tests**. This still does not replace the required Windows WDK build or live game integration test.
