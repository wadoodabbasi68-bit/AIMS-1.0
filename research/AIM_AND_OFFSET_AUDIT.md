# AIMS ORBIT — Aim, Rig, and Dump Audit

Date: 2026-11-27  
Source: `data/dumps/AllDumpedRVA.txt`, `data/dumps/TYPEINFO_DUMP.txt`, `research/aim_runtime_symbols.json`

## Dump integrity and symbol confirmation

The current curated catalog was checked against the raw text dumps by `tools/audit_dump_offsets.py`.

| Check | Result |
|---|---:|
| AllDumpedRVA source lines | 147,631 |
| TYPEINFO_DUMP source lines | 32,811 |
| Curated method RVAs | 285 / 285 exact symbol + value + line matches |
| Curated TypeInfo anchors | 21 / 21 exact symbol + VA + line matches |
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
- No target `GameAssembly.dll` binary/hash was supplied for this audit. Thus the 285/21 checks prove the catalog matches the supplied text dumps, not that the same values are valid in the currently running game binary.
- WDK driver build and actual Windows live attachment remain separate platform/runtime validations.
