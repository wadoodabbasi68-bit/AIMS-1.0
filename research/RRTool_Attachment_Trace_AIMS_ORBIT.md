# RRTool attachment and runtime trace for AIMS ORBIT

Date: 2026-11-27

## Executive finding

RRTool is an external Windows overlay with a kernel-mediated memory transport. The startup supervisor, driver mapper, kernel driver, client transport, game-specific Unity/IL2CPP discovery engine, and overlay are separate components. Build 0.3 of AIMS ORBIT does not reproduce this: its native loader starts the local AIMS application, while the Unity C# files are in-game integration components that need to be compiled into a game build. There is no AIMS external process attachment, module discovery, kernel transport, or live character reader in Build 0.3.

## RRTool startup paths in the supplied source

### All-in-one path

`2_src_port/aio_launcher.c` documents the sequence in its file header and implements it in its startup path:

1. It checks virtualization / VBS / Memory Integrity state and normally refuses the mapper path when those protections are active (`aio_launcher.c`, lines 1-24; startup around lines 1500-1620).
2. It extracts mapper, driver, overlay and WebView2 resources to a payload directory.
3. It starts `kd2.exe` and waits for it to finish (`run_mapper`, around lines 900-960).
4. It checks for the WmPort device and registry state (`driver_ready`, `driver_device_present`, `wait_for_driver`, around lines 840-880 and 950-970).
5. It waits for the named game process and a visible game window, then captures the window-owning PID (`wait_for_game`, `wait_for_menu`, around lines 970-1160).
6. It launches the overlay with the expected PID and supervises its attach status. If no game data appears before the configured timeout, it can restart the overlay with a clean runtime cache (`launch_overlay`, `supervise_overlay`, around lines 1240-1428).

The all-in-one path also contains executable masquerading and a driver-backed process-hiding option (`aio_launcher.c`, around lines 78-95 and 476-570). These are concealment features and are not suitable foundations for AIMS ORBIT.

### Split batch path

`1_run/START.bat` starts `RobRunPort.exe`; its own comments say it does not map the driver. `1_run/MAP-DRIVER.bat` is a separate mapper script. It invokes the bundled mapper and explicitly tells the operator that HVCI / Memory Integrity must be disabled. This is not the path AIMS ORBIT should copy.

### Thin loader path

`5_src_loader/loader.cpp` is only an elevated payload launcher using `ShellExecuteExW` with the `runas` verb. It searches for the AIO or overlay executable. It does not implement process attachment or driver mapping itself.

## RRTool's actual game attachment and discovery flow

### 1. Find and identify the process

`2_src_port/rr_mem.c` uses a Windows process snapshot to locate the configured executable name or accept a forced PID (`rr_attach`, around lines 450-490). The AIO supervisor can pass the PID obtained from the game window so the overlay does not accidentally select a different process with the same name (`aio_launcher.c`, around lines 79-81 and 1280-1284).

### 2. Open the WmPort device transport

`rr_mem.c` opens the WmPort device, loads/derives a session token, verifies the transport with a small read, and sends its requests through the device-control API (`rr_mem.c`, around lines 50-155). The shared request contract is in `3_src_driver/wm.h`.

### 3. Find the loaded Unity module

`rr_mem.c` obtains the target PEB and walks the target loader list to find loaded modules, including `GameAssembly.dll` (`rr_mem.h`, lines 79-99; `rr_mem.c`, around lines 492-602). This is a Windows x64 / PE / PEB-specific implementation, not a generic Unity attachment method.

### 4. Discover Unity / IL2CPP roots

`2_src_port/rr_game.c::game_init` first resolves `GameAssembly.dll`, initializes its caches, then tries a managed `UnityEntry` singleton chain and a native `GameObjectManager` path. It resolves and validates `WorldEntitiesModel`, `BattleCharacterModel`, battle and camera roots. The roster dictionary is the preferred path; heap / instance scans are fallbacks (`rr_game.c`, around lines 1401-1417 and 4887-4999).

### 5. Keep discovery and frame sampling separate

`scan_worker` refreshes scene roots and roster caches in the background. It detects world changes, clears process/scene-specific caches, and rescans as needed (`rr_game.c`, around lines 1986-2153). The sampling path publishes a snapshot for the renderer rather than making the renderer walk the live graph (`game_snapshot`, `rr_game.c`, around line 5494; `rr_game.h`).

### 6. Resolve bones and aim points

RRTool uses target-specific managed offsets, a native rig map and ancestry checks. `rr_rig_map.h` validates unique joint mappings and parent ancestry. `rr_aim.c` maps semantic groups (head, neck, chest, pelvis, arms, legs, etc.) to rig joints, chooses a projected target point and calculates steering math. It does not patch a chest offset into a head offset. The output adapter in the overlay applies the resulting input movement.

## What is reusable as a design pattern

- Explicit startup state machine with visible diagnostics and timeouts.
- Exact process identity and process-lifetime tracking.
- Module/build fingerprinting before using offsets.
- Separate module discovery, object-root discovery, roster refresh and frame sampling.
- Versioned cache invalidation after scene/process changes.
- Bounded snapshots with freshness and validity states.
- Rig-name plus hierarchy validation instead of blind numeric bone indexes.
- Pure target-selection / projection / smoothing functions separated from the input/output adapter.

## What must not be inherited

- RRTool's `kd2` vulnerable-driver mapper / manual mapping route.
- The mapper's kernel trace cleanup.
- Disabling VBS, HVCI, Memory Integrity or Hyper-V to make the mapper work.
- Process masquerading, process-list unlinking / hiding, or remote allocation / write primitives as a general-purpose interface.
- RRTool's WmPort protocol, target offsets, target process name, PE/PEB assumptions or 94-slot rig palette.

AIMS should use a documented, signed and observable runtime component if a kernel component is genuinely required. It should not try to outrank or hide from EAC. A device interface is itself an attack surface; kernel mode does not make an unrestricted memory API intrinsically secure.

## AIMS-specific gaps confirmed from the supplied project

Build 0.3 currently has:

- an offline RVA / TypeInfo index;
- a tested, sample-driven target-selection engine and UI;
- Unity C# components for integration into a game build you control;
- a native user-mode bootstrapper for launching the local AIMS application.

Build 0.3 does **not** have:

- a game process picker or exact process identity session;
- loaded-module discovery or a target module fingerprint;
- an external live memory provider;
- a kernel driver, driver package/installer, or hypervisor monitor;
- validated AIMS instance-field offsets or a runtime-verified bone palette;
- a completed external runtime-to-aim-input path.

The current AIMS dumps supply method RVAs and TypeInfo records, not complete instance-field layouts. An RVA must be tied to its owning module and exact build identity before a runtime address is formed. TypeInfo labels/addresses are not substitutes for live instance pointers.

## Recommended AIMS implementation order

1. **Runtime discovery:** add a process-selection/identity layer that enumerates candidate game processes and their loaded modules, records architecture, image path, module base/size and build fingerprint, and binds a session to one exact process instance. This step is not yet memory access.
2. **Dump-to-module validation:** determine which module owns the AIMS RVAs, verify its architecture and build identity, and refuse stale/mismatched dumps.
3. **Structured metadata:** obtain or generate class/field/method metadata for the exact AIMS build. Do not infer field offsets from method RVAs or TypeInfo anchors.
4. **Game-specific data provider:** define a narrow, documented provider contract and validate the live world/entity/camera roots in a controlled development build. Keep unknown/stale data distinct from valid zero/empty data.
5. **Rig decoder:** establish the AIMS rig schema from the actual model assets/runtime hierarchy, including joint names, parent links, optional joints and build version.
6. **Frame snapshots and aim integration:** sample only validated selected joints at the right animation phase, then feed the existing tested geometry/aim engine. Keep aim output as a separate, authorized game feature.
7. **Security validation:** if a driver is necessary, use a normally installed, signed, least-privilege driver with a strict device ACL and narrowly scoped operations. Test with platform security features enabled. Do not use a vulnerable-driver mapper or concealment features.

## Important platform mismatch to resolve in the implementation

The RRTool source targets a native Windows process named `ROB RUN.exe` and a loaded `GameAssembly.dll`. If the AIMS target is an Android game running inside an emulator, the host process/module list is not the Android app's guest process/module map; the attachment/data-provider layer must be designed for that emulator boundary instead. The supplied AIMS text dumps do not declare the executable name, owning module, ABI or exact binary hash, so this must be established by runtime discovery rather than guessed.

## Review scope

This is a static review of the supplied RRTool archive and current AIMS Build 0.3 files. No mapper, driver, or game was executed. No live pointer, address, bone layout, or EAC compatibility was validated.
