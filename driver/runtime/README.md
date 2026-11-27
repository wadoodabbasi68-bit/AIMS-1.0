# AIMS ORBIT Game Runtime Driver

`AimsOrbitGameRuntime.sys` is the driver used by the external AIMS GameAssembly reader. `AimsOrbitMonitor.sys` is a separate process/thread/image monitor and is not required by this runtime.

## Runtime sequence

1. Start/load `AimsOrbitGameRuntime.sys` before the game loads `GameAssembly.dll`.
2. The process-create callback tracks `robrun.exe`; the image-load callback records `GameAssembly.dll` only when it belongs to that process, retaining a referenced process object and its creation time, base and size.
3. Python independently discovers only `robrun.exe` + `GameAssembly.dll` using PSAPI and matches that identity tuple.
4. `ATTACH_GAME` validates that the selected tuple matches the kernel's observed GameAssembly load and a fresh PID lookup.
5. The driver pins the selected process object; process exit clears the candidate and attached references.
6. Python resolves current AIMS TypeInfo anchors, discovers the BattleModel/world/roster chain, derives getter field displacements, then samples camera, character and skeleton data.

## Shared-memory transport

The driver registers a caller-owned buffer through one bootstrap IOCTL, pins it with an MDL, maps it non-executable into system space and uses request/response events with sequence numbers. Attach/status/read-batch commands after registration travel through the shared mailbox rather than one IOCTL per read. The ABI is defined in `include/AimsOrbitRuntimeProtocol.h` and mirrored by `src/aims_orbit_next/shared_runtime_channel.py`.

Protocol v2 limits: up to 128 read ranges per batch, 4096 bytes per range and 64 KiB total. Runtime read operations are bounded and read-only. The worker snapshots the writable user request into kernel-owned storage before validating or consuming ranges, preventing request-field changes from altering an address or response offset after validation. The GameAssembly candidate is also rechecked against the currently tracked robrun.exe object under the process-state lock. The channel is a single-request-at-a-time mailbox, not a lock-free multi-producer ring.

## Build

In Visual Studio 2026 Developer PowerShell with the matching x64 SDK/WDK toolchain pinned by `packages.config` (10.0.28000.2526):

```powershell
.\build_game_runtime.ps1 -Configuration Release -Platform x64
```

Expected output: `bin\runtime\Release\AimsOrbitGameRuntime.sys`.

## Important live-game behavior

The image callback does not retroactively observe a module that was loaded before the driver started. Start the driver first, then launch/restart the game. Studio matches PID, creation time, module base and image size before opening the shared channel.

The Python tests cover protocol sizes, source contracts and synthetic runtime readers. They do not replace WDK compilation or live Windows VM/game validation.
