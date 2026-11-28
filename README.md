# AIMS ORBIT — External Game Runtime Build 1.3.1

AIMS ORBIT v1.3.1 is the external GameAssembly runtime branch. It does **not** require a Unity C# plugin or an in-game telemetry bridge. The Python Studio attaches to the selected game process through `AimsOrbitGameRuntime.sys`, resolves the current build's IL2CPP roots from the supplied AIMS dumps, samples validated camera/character/bone data, then feeds the standalone ESP overlay and external aim engine.

## Runtime architecture

```text
AIMS ORBIT Studio (Python)
  ├─ Process/module discovery: GameAssembly.dll + PID/creation-time/module tuple
  ├─ SharedMemoryRuntimeChannel (ABI v2)
  │    └─ one bootstrap IOCTL, then MDL-pinned shared-memory batches (up to 128 ranges / 64 KiB)
  ├─ AimsGameRuntime
  │    ├─ TypeInfo VA -> RVA using the selected PE ImageBase
  │    ├─ verify Il2CppClass names
  │    ├─ discover BattleModel -> BattleEntitiesModel -> WorldEntitiesModel
  │    ├─ discover BattleCharacter array/List/dictionary roster
  │    └─ correlate getter displacements against verified target class pointers
  └─ ExternalFeatureRuntime
       ├─ ExternalSnapshotSampler: camera + character + dynamic skeleton pose
       ├─ MotionEstimator: per-entity/per-bone velocity and acceleration
       ├─ AimEngine: target priorities, lock stability, damped smoothing, Classic/Aim AI
       └─ UDP 127.0.0.1:38631 -> standalone transparent ESP overlay
```

## Which driver is used

- `driver/runtime/AimsOrbitGameRuntime.c` builds `AimsOrbitGameRuntime.sys`. This is the driver used by the external game reader and shared-memory channel.
- `driver/AimsOrbitMonitor.c` is the separate legacy process/thread/image event and handle-audit monitor. Its optional UI is labelled **Legacy Monitor**; it is **not required** for the external GameAssembly reader or automatic aim/telemetry flow.
- `AimsOrbitGameRuntime.sys` must be loaded before the game loads `GameAssembly.dll`, because the driver records the image-load event. If the game is already at the menu, restart it after the driver is running.

The reader checks the exact PID, process creation time, GameAssembly base and image size before attaching. A process exit clears its pinned references. Every read is bounded, batched and read-only. Protocol v2 raises each request from 16 to 128 ranges while retaining the 64 KiB batch ceiling; the Python client retries failed batches range-by-range so one stale actor does not discard all valid peers.

## Build the game runtime driver

On Windows, use **Visual Studio 2026** with the matching x64 Windows SDK/WDK toolchain. This source tree pins the WDK NuGet package set at `10.0.28000.2526` for CI builds:

```powershell
.\build_game_runtime.ps1 -Configuration Release -Platform x64
```

Expected output:

```text
bin\runtime\Release\AimsOrbitGameRuntime.sys
```

The driver has not been compiled in this Linux build environment. See `WINDOWS_BUILD_AND_FIRST_RUN.md` for the exact Windows build and first-run sequence. Use your existing driver-loading workflow to load `AimsOrbitGameRuntime.sys`; AIMS Studio does not include a mapper or driver loader.

## Run and attach

1. Build `AimsOrbitGameRuntime.sys` with the command above.
2. Load it with your existing mapper before starting the game. Then launch/restart `robrun.exe` so `GameAssembly.dll` is observed.
3. Start AIMS ORBIT with `run_aim_studio.bat` as Administrator.
4. Studio automatically connects to the device, waits for `robrun.exe` + `GameAssembly.dll`, verifies process identity, attaches, and resolves the AIMS TypeInfo/root/roster/camera chain from the supplied dumps.
5. When the camera and active roster validate, Studio starts the saved external aim/telemetry profile and launches the overlay. The default first-run profile enables ESP and aim assist; both remain configurable in the UI.
6. Aim input is gated to the selected PID's foreground window and configured Hold/Toggle activation key. The current output backend emits relative mouse deltas; it does not write game rotation memory.

## Current dump provenance

`data/dumps/AllDumpedRVA.txt` and `data/dumps/TYPEINFO_DUMP.txt` are the source of truth for the method RVA and TypeInfo catalog. Their hashes are recorded in `research/aim_runtime_symbols.json` and `reports/dump_audit.json`.

Examples of current method RVAs:

| Symbol | RVA |
|---|---:|
| `BattleModel.get_BattleEntitiesModel` | `0x7AAF90` |
| `BattleModel.get_BattleCameraModel` | `0x93B120` |
| `BattleEntitiesModel.get_WorldEntitiesModel` | `0x8E1B30` |
| `WorldEntitiesModel.get_BattleCharacters` | `0x93B510` |
| `BattleCharacterModel.get_SkeletonModel` | `0x926CA0` |
| `BattleCharacterModel.get_SkeletonAnimationModel` | `0x926D30` |
| `SkeletonModel.GetBoneData` | `0x48C0760` |
| `SkeletonModel.GetBonesData` | `0x48C09E0` |
| `SkeletonModel.GetLocalPositionOrientation` | `0x48C0B60` |
| `SkeletonAnimationModel.GetSkeletonWorldOrientation` | `0x48BF4E0` |
| `BattleCameraModel.get_Position` | `0x97E9F0` |
| `BattleCameraModel.get_Forward` | `0xAB73E0` |
| `PlayerRotationInputModel.SetRotation` | `0xC51850` |

These are method RVAs and TypeInfo anchors, **not instance-field offsets**. AIMS converts TypeInfo preferred VAs using the actual PE ImageBase, verifies runtime class names, examines current getter machine code and cross-validates discovered fields against live object classes and values. It does not copy RRTool's older field offsets because its recorded GameAssembly hash differs.

## Live sampling and features

- **Roster:** current BattleCharacter array/List views and dictionary entry arrays are refreshed while the runtime runs. Dictionary entry arrays are re-read after resize/rehash; candidate values must have the verified BattleCharacter class pointer. Candidate class checks are grouped into shared-memory batches.
- **Camera:** position, forward/right/up or orientation and FOV are resolved from the live camera chain. If the FOV getter is not validated, the configured fallback FOV is used.
- **Bones:** SkeletonConfig getters determine count, stride, quaternion/length offsets and semantic indices. The skeleton's current float-array pointer is reread every sample and its class, length and pose shape are validated before reconstruction. For ordinary pose arrays, pointer, header and payload reads are grouped across characters.
- **Aim Assist:** selected semantic bone, angular FOV, range and acquisition gates, configurable target priority (balanced/crosshair/nearest/game-engaged), minimum lock duration, sticky-target hysteresis, critically damped smoothing by default, optional exponential smoothing, deadzone, vector turn-rate cap, and sub-pixel mouse output accumulation.
- **Aim AI:** adaptive per-entity/per-bone alpha-beta-gamma tracking. Confidence now includes innovation quality and sampling jitter, not just sample count. It uses game velocity during warm-up only when the runtime confirms the getter field resolved; otherwise it relies on per-bone motion. Acceleration influence is confidence-weighted, teleport/stale tracks reset, and combined lead including projectile drop is clamped. Latency compensation defaults to 0 ms. This is a kinematic predictor, not a trained neural network.
- **ESP:** boxes from projected bone bounds, skeleton lines from available semantic points, names, distance, optional health bars, tracers, FOV ring and overlay outline halo.

## Known runtime limits

- Team classification is fail-closed: if the local and remote roles are not both validated, the actor is marked `team_known=false`, displayed neutrally when **Show unknown-team players** is enabled, and excluded from aim selection.
- The native current-target signal is resolved through `BattleModel.get_AimTargetModel` and `AimTargetModel.get_HasTarget/get_CharacterId` when those live class links validate. `Game target first` only prioritizes a confirmed target ID; otherwise acquisition falls back to the configured near gate.
- Visibility/line-of-sight is currently unknown. The live **Require line of sight** control is disabled until a per-character visibility/occlusion link is validated. The dump contains `BattleCharacterVisibleModel` getters, but no confirmed owning-object link for each character; no visibility/occlusion state is fabricated.
- Glow is a multi-outline overlay effect, not an in-game material/shader effect.
- Health and names appear only when their model chains and getter fields validate in the target build.
- The UI only offers currently supported semantic joints: Head1, optional Head2/Head top, Neck, Spine3/upper chest, Spine2/chest and geometrically validated Root/pelvis. Shoulder/hand/knee/foot choices were removed; `LegsIndex` is not mislabelled as pelvis. Full `BonesHierarchyData` remains unvalidated.
- The `PlayerRotationInputModel.SetRotation` RVA is displayed as a symbol reference only; the current external aim output uses foreground-gated `SendInput` mouse deltas, not a direct call or memory write to that method.
- This environment can run Python/unit tests and UI construction checks, but cannot compile the WDK driver or verify live Windows GameAssembly reads. A Windows VM/game session is still required for runtime validation.

## Tests

```powershell
py -3 -m unittest discover -s tests -v
```

See `BUILD_STATUS.md`, `BUILD_FIX_1.2.3.md` and `research/AIM_AND_OFFSET_AUDIT.md` for the latest validation. Run `py -3 tools\audit_dump_offsets.py` to verify the complete curated method/TypeInfo catalog against the supplied raw dumps; the audit must report 290/290 method entries and 22/22 TypeInfo anchors.

## Build online without downloading WDK locally

A GitHub Actions workflow is included at `.github/workflows/build-driver.yml`. Upload this project to a private GitHub repository, open **Actions**, choose **Build AIMS ORBIT Game Runtime Driver**, then select **Run workflow**. The hosted Windows runner restores the WDK/SDK NuGet packages and uploads `AimsOrbitGameRuntime.sys` as an artifact. See `BUILD_ONLINE_GITHUB_ACTIONS.md` for the exact steps.


## Build 1.2.3 WDK compile fix

The protocol header now uses WDK-native fixed-width aliases (`UCHAR`, `ULONG`, `LONG`, `ULONGLONG`, `LONGLONG`) and no longer includes the user-mode MSVC `<stdint.h>` header or C11-only `_Static_assert` declarations in the kernel translation unit. The driver source asserts the protocol-v2 x64 ABI sizes with WDK `C_ASSERT`: request 2,096 bytes, response 66,616 bytes, and shared channel 68,720 bytes. See `BUILD_FIX_1.2.3.md`.


## Build 1.3.1 aim quality and offset audit

- Removed unsupported limb bone choices and the duplicate `spine` alias. The UI exposes only semantic bones actually produced by the current SkeletonConfig resolver: Head, optional Head top, Neck, Upper chest, Chest and conditional Root/pelvis. Legacy profiles are migrated (`spine` to `chest`, unsupported limb selections to `head`).
- Corrected pelvis semantics: only a geometrically plausible `RootIndex` may be reported as pelvis; `LegsIndex` is never reused as pelvis. Head2 is now an optional separate Head top point rather than silently replacing Head1.
- Improved Aim AI warm-up: confidence-poor bone tracks blend with game velocity only if the `BattleCharacterModel.get_Velocity` getter field resolved; unresolved values are no longer assumed to be valid zero or nonzero velocity.
- Added target priority policies (balanced/crosshair/nearest/game-engaged), a configurable minimum target-lock duration, and exact critically damped angular smoothing with exponential response retained as an option.
- Aim AI gains adapt to per-sample pose innovation quality; confidence accounts for tracking warm-up and time-step jitter. Final lead, including ballistic drop, remains bounded by `ai_max_lead_m`.
- Reduced full heap scans used to resolve player names from every 2 seconds to a 15-second interval, with a 3-second minimum between scans following newly seen actors.
- Fixed acquisition so unknown engagement is never treated as confirmed game-target engagement. Live LOS control is disabled until a real visibility/occlusion relationship is validated.
- Added `tools/audit_dump_offsets.py` and `research/dump_validation_report.json`: all 290 curated method RVAs and all 22 TypeInfo anchors match exact symbols, values and source lines in the supplied dumps; both dump hashes match catalog metadata.
- See `research/AIM_AND_OFFSET_AUDIT.md` for the confirmed symbol table, runtime data-flow audit, supported bones and unresolved live-build checks.
