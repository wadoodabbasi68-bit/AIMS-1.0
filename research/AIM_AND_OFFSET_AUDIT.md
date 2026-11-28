# AIMS ORBIT — Aim, Rig, and Dump Audit

Date: 2026-11-27  
Source: `data/dumps/AllDumpedRVA.txt`, `data/dumps/TYPEINFO_DUMP.txt`, `research/aim_runtime_symbols.json`

## Dump integrity and symbol confirmation

The current curated catalog was checked against the raw text dumps by `tools/audit_dump_offsets.py`.

| Check | Result |
|---|---:|
| AllDumpedRVA source lines | 147,631 |
| TYPEINFO_DUMP source lines | 32,811 |
| Curated method RVAs | 290 / 290 exact symbol + value + line matches |
| Curated TypeInfo anchors | 22 / 22 exact symbol + VA + line matches |
| Raw dump SHA-256 checks | Both match catalog metadata |

- `AllDumpedRVA.txt`: `bafb1fed942d029762c640bad5fd9d23169ea81e8923972aa4ddb7f732219fdd`
- `TYPEINFO_DUMP.txt`: `860b04f7aa0602f821fba9fec933342a7da2583a39263f05bfabe54ed036d651`

The machine-readable details are in `research/dump_validation_report.json`.

## Core method RVAs confirmed against the current text dump

| Runtime area | Symbol | RVA | Source line |
|---|---|---:|---:|
| Character identity | `BattleCharacterModel.get_Id` | `0x7BB080` | 12690 |
| Character root | `BattleCharacterModel.get_CenterPosition` | `0x926BC0` | 12660 |
| Alive state | `BattleCharacterModel.get_IsDead` | `0x926BE0` | 12696 |
| Role/team | `BattleCharacterModel.get_Role` | `0x926D80` | 12724 |
| Skeleton object | `BattleCharacterModel.get_SkeletonModel` | `0x926CA0` | 12731 |
| Animated skeleton | `BattleCharacterModel.get_SkeletonAnimationModel` | `0x926D30` | 12730 |
| Transform object | `BattleCharacterModel.get_Transform` | `0x8B1A20` | 12741 |
| Replicated transform | `BattleCharacterModel.get_ReplicatedTransform` | `0x8E1B30` | 12719 |
| Velocity | `BattleCharacterModel.get_Velocity` | `0x926DF0` | 12745 |
| Camera position | `BattleCameraModel.get_Position` | `0x97E9F0` | 12229 |
| Camera forward | `BattleCameraModel.get_Forward` | `0xAB73E0` | 12226 |
| Camera orientation | `BattleCameraModel.get_Orientation` | `0xB1A450` | 12228 |
| Native target model | `BattleModel.get_AimTargetModel` | `0x926B40` | 13879 |
| Target character ID | `AimTargetModel.get_CharacterId` | `0x7AA080` | 1697 |
| Target presence | `AimTargetModel.get_HasTarget` | `0x90C8D0` | 1699 |
| Skeleton pose data | `SkeletonModel.GetBoneData` | `0x48C0760` | 112488 |
| Skeleton pose array | `SkeletonModel.GetBonesData` | `0x48C09E0` | 112489 |
| Local pose decode | `SkeletonModel.GetLocalPositionOrientation` | `0x48C0B60` | 112491 |
| Head index | `SkeletonConfig.get_Head1Index` | `0x9984F0` | 112447 |
| Head2 index | `SkeletonConfig.get_Head2Index` | `0x8E1B10` | 112448 |
| Neck index | `SkeletonConfig.get_NeckIndex` | `0x8C46E0` | 112450 |
| Root index | `SkeletonConfig.get_RootIndex` | `0xB2BD20` | 112451 |
| Spine2 / chest index | `SkeletonConfig.get_Spine2Index` | `0x9ED4A0` | 112452 |
| Spine3 / upper chest index | `SkeletonConfig.get_Spine3Index` | `0x8C4780` | 112453 |
| Game rotation API reference | `PlayerRotationInputModel.SetRotation` | `0xC51850` | 92527 |

## Relevant TypeInfo anchors confirmed against the current text dump

| Class | TypeInfo VA | Source line |
|---|---:|---:|
| `BattleCharacterModel` | `0x000000018823FFD0` | 25324 |
| `SkeletonModel` | `0x0000000188246380` | 26062 |
| `BattleCameraModel` | `0x000000018823C210` | 24868 |
| `AimTargetModel` | `0x0000000188204660` | 18186 |
| `AimAssistModel` | `0x00000001882027C8` | 17958 |
| `PlayerBattleModel` | `0x000000018827C408` | 32496 |
| `UnityEngine.Animator` | `0x00000001882199C8` | 20718 |
| `UnityEngine.Transform` | `0x00000001881B6750` | 8860 |

## What the current external runtime actually resolves

1. Finds the selected process and `GameAssembly.dll`, then validates process identity and module metadata.
2. Probes class TypeInfo anchors and verifies class names before using class pointers.
3. Resolves BattleModel/camera/character roots and refreshes array, List, and dictionary-backed character collections.
4. Infers simple getter field displacements from current method bytes, then corroborates pointer fields against target TypeInfo class pointers and plausible values.
5. Samples character position, velocity, ID, death state, role, health where the model chain is validated, and the game's current `AimTargetModel` target ID where that model chain resolves.
6. Samples validated SkeletonModel float-array pose data and uses the current SkeletonConfig getter indices to reconstruct semantic world-space points.
7. Projects ESP telemetry from the same snapshot; the Python overlay consumes frames through the local UDP stream.
8. The AimEngine consumes per-bone position history. Classic mode uses game-provided character velocity; Aim AI uses an alpha-beta-gamma per-entity/per-bone motion estimator, confidence-weighted acceleration, bounded prediction horizon/lead, and optional iterative projectile flight-time plus gravity compensation.
9. Mouse correction is sent through foreground-gated `SendInput`; it is not a direct call to `PlayerRotationInputModel.SetRotation` and does not write that method RVA.

## Bone availability is intentionally limited

The current dump-derived SkeletonConfig path provides these semantic choices, if the live rig exposes valid indices and geometry:

- Head (Head1)
- Head top (Head2, optional)
- Neck
- Upper chest (Spine3)
- Chest (Spine2)
- Root / pelvis (optional; only when RootIndex passes the geometry check)

The prior UI advertised shoulder/hand/knee/foot entries without a validated hierarchy map. Those unsupported choices have been removed. `LegsIndex` is not relabelled as pelvis. The separate `BonesHierarchyData` payload format is still not validated, so full limb skeletons are not claimed.

## Aim and Aim AI audit

**Classic aim**: selected semantic bone, angular FOV cone, range and acquisition gates, configurable target priority (`balanced`, `crosshair`, `nearest`, `engaged`), minimum target-lock duration, sticky-target hysteresis, critically damped smoothing by default (exponential mode remains available), angular deadzone, vector turn-rate cap and sub-pixel mouse-delta accumulation. Game engagement only receives priority when the native AimTargetModel link is positively validated.

**Aim AI**: a deterministic kinematic predictor, not a trained neural network. It maintains per-entity/per-bone alpha-beta-gamma tracks, adapts gains to pose innovation quality, estimates confidence from both sample warm-up and timing jitter, and resets on teleport/discontinuity or stale gaps. It uses game velocity during warm-up only when the live getter field was actually resolved; otherwise it relies on measured per-bone motion. Prediction horizon, acceleration contribution, maximum lead, latency and optional projectile speed/gravity are bounded. Extra latency compensation defaults to `0 ms`; measure end-to-end latency before adding a value.

## Explicitly unresolved

- Live line-of-sight / occlusion is not resolved. The live UI option is disabled; enabling `require_line_of_sight` on a synthetic frame is supported, but a live external frame currently reports LOS as unknown.
- Live visibility (`BattleCharacterVisibleModel`) has a TypeInfo and getters in the dump, but the dump does not show a validated owning-object link from each character. The ESP therefore reports visibility as unknown rather than fabricating a visible/hidden state.
- Full `BonesHierarchyData` layout and named limb bones are not resolved.
- Managed field offsets are not listed in either supplied text dump. They are inferred from live getter instruction bytes and checked against live object samples. They must be confirmed against the actual target `GameAssembly.dll` build.
- No target `GameAssembly.dll` binary/hash was supplied for this audit. Thus the 290/22 checks prove the catalog matches the supplied text dumps, not that the same values are valid in the currently running game binary.
- WDK driver build and actual Windows live attachment remain separate platform/runtime validations.

## 2026-11-28 aim/ESP source review and corrections

The following application-side corrections were made after reviewing the current v1.3.1 source:

- Getter byte scanning now walks supported x64 instruction boundaries, consumes immediate/displacement operands correctly, recognizes `ENDBR64`, `MOVAPS`, and `MOVSXD`, and stops at the first decoded return or unsupported instruction. This prevents opcode-looking bytes inside immediates from being treated as getter instructions. Unknown instruction forms fail closed.
- Fixed a sampler variable-shadowing defect that discarded the batched `BattleCharacterModel.get_LookDirection` values before bone reconstruction.
- Skeleton reconstruction now normalizes local and accumulated quaternions before applying rotations. If no valid look vector or unambiguous degree-valued transform yaw exists, it omits world-space bones rather than inventing yaw zero.
- Unity camera FOV selection no longer takes the first plausible camera instance. If scanned camera FOV values disagree and a BattleCamera-to-Unity-Camera link is not verified, the runtime falls back to the configured vertical FOV and logs a warning.
- ESP telemetry now preserves explicit `cop`, `criminal`, `civilian`, and `prisoner` categories, carries alive-state validity separately from the alive value, and keeps unknown alive-state entities neutral instead of treating them as confirmed alive or dead.
- Telemetry packets carry a sender session epoch/ID. The overlay accepts a new runtime session whose sequence restarts at 1 and rejects delayed packets from an older session.

The FOV guide remains circular: for the current perspective projection, which uses Unity's vertical FOV and a square-pixel viewport, horizontal and vertical focal scales are equal. An ellipse would be incorrect for this centered angular-radius guide.

## Verification boundary

The dump catalog currently contains **290 method RVAs** and **22 TypeInfo anchors**, all matching the supplied raw text dump values and source lines. These are not instance-field offsets. The sampler infers field displacements from the loaded getters and cross-checks live object samples. The uploaded archive did not include the target `GameAssembly.dll` or `robrun.exe`; therefore this source review cannot confirm field displacements against a live target binary, nor claim in-game aim/ESP correctness.
