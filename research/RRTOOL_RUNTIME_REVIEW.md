# RRTool Runtime Review and AIMS ORBIT Design

Reviewed all four Markdown files present in the extracted RRTool source folder:

1. `README.md`
2. `BUILD.md`
3. `SINGLE_BUILD.md`
4. `5_src_loader/README.md`

The source tree was also inspected in `2_src_port/rr_mem.*`, `rr_unity.*`, `rr_game.*`, `rr_draw.*`, `rr_esp.*`, `3_src_driver/wm.h`, and `3_src_driver/wm_drv.c` to validate the documented flow.

## 1. What RRTool's runtime actually does

The default README/BUILD path describes a layered external runtime:

1. The launcher supervises payload startup, checks for the game process/window, and restarts the overlay if its initial attach produces no player cache.
2. The driver exposes a device transport. `rr_mem.c` opens the WmPort device and implements process attach, module enumeration, reads and batched reads through the wire contract in `wm.h`.
3. The overlay's discovery worker resolves Unity/IL2CPP roots, the battle world, roster and related entity collections. The fast path follows known object links; a bounded heap-region scan is the fallback.
4. A separate sampling path reads current transform/rig data and publishes stable snapshots. Camera state is sampled separately near rendering.
5. ESP and radar render from snapshots; aim logic and UI settings consume their own configuration/state.

The important architectural lesson is separation of concerns: transport does not understand game classes; the user-mode game runtime owns IL2CPP discovery and object validation; render/aim features consume the resulting snapshots.

## 2. RRTool transport contract

`wm.h` defines a METHOD_BUFFERED IOCTL family including read, write, base, PEB, region, batch, allocation, context and other commands. `rr_mem.c` packages requests and calls `NtDeviceIoControlFile`. The driver copies bytes into the buffered reply. The documented batching path supports several entries per request and splits large work into bounded chunks.

The module lookup path uses Windows process/module information and PEB loader-list traversal. That implementation is Windows-layout-specific. Its offsets and names belong to RRTool's target build and are not AIMS offsets.

## 3. RRTool IL2CPP/runtime discovery

`rr_unity.h` documents a compact set of IL2CPP object/string/array/list/dictionary layout assumptions used by its parser. `rr_game.c` first tries known class/instance roots, then validates object class pointers and collection bounds. When the fast world/roster path is unavailable, a background worker performs time-boxed heap scanning and rotates its scan cursor. Cache entries are revalidated; scene changes discard stale state.

The snapshot path samples entity transform and rig information, publishes caller-owned data, then samples camera state. The README explicitly warns that reads are not atomic with Unity's update thread; sequence/frame checks, identity revalidation and stale-pose handling reduce inconsistent snapshots but do not make them atomic.

## 4. Documentation discrepancy

`SINGLE_BUILD.md` describes an alternate unified build and calls its shared-memory arrangement `SmxRing`, while the default `README.md` and `BUILD.md` describe the WmPort METHOD_BUFFERED IOCTL transport as the standard build. These documents are not perfectly aligned. This implementation follows the source-validated default WmPort flow as the reference and adopts a separate shared-memory data plane for AIMS. It does not claim that the alternate SINGLE_BUILD wiring is the same implementation.

`5_src_loader/README.md` describes FFLoader as a thin elevated launcher. It is not the game-discovery engine or the memory transport.

## 5. AIMS ORBIT runtime design

AIMS keeps the same high-level separation (driver transport -> IL2CPP discovery -> validated object graph -> snapshots -> feature consumers), but changes the transport and uses only symbols from the supplied AIMS dumps.

### Driver-side routine

- Register `PsSetLoadImageNotifyRoutine` and record user-mode `GameAssembly.dll` load events.
- Retain the exact `EPROCESS` object plus PID, creation time, module base and size.
- Accept attachment only when the Python-discovered process/module tuple matches the driver's image-load record and a fresh PID lookup returns the same process object.
- Pin a caller-owned shared buffer with an MDL, map it into system space, and reference two user event objects.
- Use a PASSIVE_LEVEL worker thread to process sequence-numbered requests from shared memory.
- Support ping, attach, detach, status and bounded read batches. Reads are read-only, max 4 KiB per item, 128 descriptors and 64 KiB per batch (current ABI v2).
- Clear target references when the process exits or the client closes.

Only channel registration/unregistration uses DeviceIoControl. Subsequent data requests are passed through the shared memory channel. This is different from RRTool's per-operation METHOD_BUFFERED IOCTL memory transport.

### Python runtime routine

1. PSAPI enumerates processes and loaded modules to find `GameAssembly.dll` candidates.
2. AIMS opens the runtime device and registers the shared buffer/events.
3. Python requests `ATTACH_GAME` using PID, process creation time, image base and image size. The driver cross-checks these values against its own load-image callback record.
4. `LiveGameAssemblyInspector` converts TypeInfo preferred VAs to RVAs using the local PE's ImageBase, reads live TypeInfo slots, and verifies `Il2CppClass` names.
5. Getter machine-code patterns are analyzed only as candidate field displacements. A pointer field is accepted only when the target's first qword matches a separately verified target class pointer.
6. `AimsGameRuntime.resolve_root_chain()` tries the AIMS BattleModel -> BattleEntitiesModel -> WorldEntitiesModel/camera path and separately finds BattleCharacterModel objects. It validates SkeletonModel, SkeletonAnimationModel and Unity Animator references against live TypeInfo class pointers.
7. The current external sampling worker consumes only corroborated object links and builds frame snapshots for the ESP/aim engines; stale collection and pose references are revalidated during refresh.

## 6. AIMS symbols used

Newly added root TypeInfo anchors are read from the current `TYPEINFO_DUMP.txt`:

| TypeInfo symbol | Preferred VA | Source line |
|---|---:|---:|
| `Game.Battle.BattleModel_TypeInfo` | `0x1882496E8` | 26440 |
| `Game.Battle.BattleEntitiesModel_TypeInfo` | `0x188245928` | 25984 |
| `Models.Models.WorldEntities.WorldEntitiesModel_TypeInfo` | `0x1882295C8` | 22634 |
| `Game.Battle.BattleUpdater_TypeInfo` | `0x1882551C8` | 27820 |
| `Models.Models.PlayerBattle.PlayerBattleModel_TypeInfo` | `0x18827C408` | 32496 |

Newly catalogued root getters are read from the current `AllDumpedRVA.txt`:

| Method | RVA | Source line |
|---|---:|---:|
| `BattleModel.get_BattleEntitiesModel` | `0x7AAF90` | 13888 |
| `BattleModel.get_BattleCameraModel` | `0x93B120` | 13886 |
| `BattleEntitiesModel.get_EntityModels` | `0x916120` | 13449 |
| `BattleEntitiesModel.get_WorldEntitiesModel` | `0x8E1B30` | 13457 |
| `WorldEntitiesModel.get_BattleCharacters` | `0x93B510` | 141330 |

The supplied dumps contain method RVAs and TypeInfo preferred VAs, not a complete instance-field table or a verified bone palette. All field displacements remain runtime-derived candidates until class-pointer cross-validation succeeds.

## 7. What is not claimed yet

- The new WDM source has not been built with WDK in this Linux environment.
- Driver load, GameAssembly image callback delivery and shared-memory handshake have not been exercised on Windows.
- The heap scans/root-chain resolver have not yet run against a live game process.
- This build does not yet publish player transforms/bones to the ESP renderer or feed aim output. It establishes the driver-backed runtime and dynamic root/rig link discovery stage.
- No RRTool numeric RVA, field offset, GOM address or rig palette is reused for AIMS.

## 8. AIMS roster collection expansion (Build 0.9)

The current `TYPEINFO_DUMP.txt` contains these BattleCharacter collection anchors:

| TypeInfo symbol | Preferred VA | Source line |
|---|---:|---:|
| `System.Collections.Generic.List_BattleCharacterModel__TypeInfo` | `0x188186EE0` | 3086 |
| `Framework.Core.Collections.ReadOnly.Dictionary_int__BattleCharacterModel__TypeInfo` | `0x188187538` | 3133 |
| `Models.Models.BattleCharacter.BattleCharacterModel[]_TypeInfo` | `0x1881A2128` | 6378 |
| `System.Collections.Generic.Dictionary_int__BattleCharacterModel__TypeInfo` | `0x1881B9828` | 9229 |

`game_runtime.py` now attempts to resolve the `WorldEntitiesModel.get_BattleCharacters` result against these collection classes. If the verified collection is a `BattleCharacterModel[]`, it validates the array class pointer and filters the contents against independently scanned `BattleCharacterModel` instances. If it is `List<BattleCharacterModel>`, it scans the live List object for a candidate reference whose array header matches the independently verified `BattleCharacterModel[]` class, then validates its contents. The List backing field is discovered at runtime; no List member offset is embedded in the project.

The dictionary and read-only dictionary TypeInfo anchors are also probed and their getter links can be corroborated, but dictionary entry-array enumeration is not yet implemented. The active-roster result is therefore currently complete only when the live collection is an array or a List with a discoverable backing array.

## 9. Transport comparison: AIMS vs. RRTool documentation

The RRTool docs describe two transports and they should not be conflated:

- Default `README.md` / `BUILD.md`: WmPort requests use a METHOD_BUFFERED IOCTL path.
- `SINGLE_BUILD.md`: describes SmxRing as a shared-memory bridge between its integrated executable and driver, with a ring-oriented deployment model.

AIMS does not copy either protocol. Its `AimsOrbitGameRuntime` registers one caller-owned fixed-size mailbox through a bootstrap IOCTL. The buffer is pinned using an MDL, mapped into system space as non-executable, and paired with referenced request/response event objects. The worker processes one sequence-numbered request at a time. Reads are bounded into at most 128 descriptors, 4 KiB each, 64 KiB total (current ABI v2). This is an event-driven request/response mailbox rather than a per-read IOCTL family or a multi-device SmxRing scheme.

This is an implementation distinction, not a claim that shared-memory communication is a novel category. The game-specific discovery remains in Python, with all AIMS RVAs/TypeInfo anchors sourced from the two bundled AIMS dumps.
