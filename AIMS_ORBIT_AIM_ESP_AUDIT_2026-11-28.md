# AIMS ORBIT v1.3.1 — Aim Assist, Offset, Telemetry and ESP Audit

**Audit date:** 2026-11-28  
**Scope:** Current AIMS ORBIT source tree supplied by the user, including aim engine, live GameAssembly introspection, external snapshot sampler, motion estimator, telemetry sender/parser, Windows ESP overlay, dump catalog and regression tests.

## Executive result

The application has a coherent source-level pipeline from a driver-backed read session to a sampled camera/character frame, the aim engine, and the ESP telemetry overlay. The main problem was not a single static offset table: method RVAs and TypeInfo anchors are present in the dumps, while managed instance-field displacements are inferred at runtime from getter instructions and checked against live objects.

This source audit corrected several data-integrity defects and tightened the resolver so it rejects ambiguous or unsupported data rather than fabricating aim/ESP coordinates. It does **not** prove that every live field displacement is correct for the currently installed game build. The supplied archive did not contain `GameAssembly.dll` or `robrun.exe`, so there was no target binary or live process against which to verify those runtime field displacements.

## Offset findings

### What the dumps confirm

The current catalog audit passes:

- **290/290 method RVAs** match symbol name, value and source line in `AllDumpedRVA.txt`.
- **22/22 TypeInfo anchors** match symbol name, preferred VA and source line in `TYPEINFO_DUMP.txt`.
- Both raw dump SHA-256 values match the catalog metadata.
- Catalog count metadata now agrees with the actual arrays.

These values are not interchangeable:

- A **method RVA** identifies code inside `GameAssembly.dll`.
- A **TypeInfo preferred VA** identifies a metadata slot in the dump's preferred image layout and must be converted using the live PE ImageBase.
- An **instance-field displacement** is an offset from a live object pointer. It is not listed as a universal value in the supplied dumps.

### How AIMS resolves live fields

The current application reads getter code from the loaded `GameAssembly.dll`, extracts supported direct field loads, and tests candidate displacements against live object samples. Pointer relationships receive stronger validation: the candidate pointer is checked against a separately verified target TypeInfo class pointer. Scalar/vector/quaternion candidates are checked for type, range, shape and support. Equal-scoring competing offsets are rejected as ambiguous.

Relevant getter families include:

- Character position: `BattleCharacterModel.get_CenterPosition`, with corroborated replicated-transform and transform-coordinate fallbacks.
- Character motion and facing: `BattleCharacterModel.get_Velocity` and `BattleCharacterModel.get_LookDirection`.
- Character identity and state: `BattleCharacterModel.get_Id` and `BattleCharacterModel.get_IsDead`.
- Camera basis: `BattleCameraModel.get_Position`, `get_Forward`, `get_Right`, `get_Up`, with `get_Orientation` quaternion fallback.
- Camera FOV: `Camera.get_fieldOfView`, accepted only when scanned values are consistent; otherwise configured vertical FOV is used with a warning.
- Rig data: `BattleCharacterModel.get_SkeletonModel` and current `SkeletonConfig` index getters.
- Team/role: concrete `PlayerRoleDescription` boolean getters.
- Native engagement: `BattleModel.get_AimTargetModel` and the target-presence/character-ID getters.

The x64 getter scanner now walks supported instruction boundaries, consumes immediate and displacement bytes correctly, recognizes common getter instructions including `ENDBR64`, `MOVAPS`, and `MOVSXD`, and stops at a decoded return or an unsupported instruction. This is a conservative decoder for the getter subset, **not a complete x64 disassembler**. Unrecognized forms fail closed.

## Aim-assist review

### Runtime data and target eligibility

The engine only considers a candidate when its identity exists, team is positively known, it is on the opposing faction, alive state is positively known and alive, its sample is fresh, the requested semantic bone is present and finite, and it is within configured distance and FOV. Optional line-of-sight filtering is fail-closed, but the live sampler does not currently resolve visibility/occlusion; therefore `require_line_of_sight` must remain off for live data until that link is verified.

Target selection supports crosshair, nearest, engaged and balanced priorities, with an engagement preference only when the native AimTargetModel chain resolves. Sticky-target hysteresis, minimum lock duration, critically damped/exponential smoothing, a deadzone and a vector turn-rate cap are implemented. Aim AI uses a bounded alpha-beta-gamma motion estimate, confidence-weighted acceleration, capped lead and optional projectile travel/gravity compensation. It is a deterministic kinematic predictor, not a trained neural network.

### Aim corrections and input

The engine produces angular yaw/pitch corrections from the camera basis and selected world-space bone. The runtime converts those corrections to relative mouse deltas using a configurable counts-per-degree scale and preserves fractional counts across frames. Input is gated by the configured activation key and the game being the foreground window. The current path uses Windows `SendInput`; it does not invoke the game's `PlayerRotationInputModel.SetRotation` method and does not write rotation memory.

### Corrections made

1. Fixed a sampler variable-shadowing bug that discarded the batched `LookDirection` values before the heading/bone reconstruction stage.
2. Removed the zero-yaw fallback. If no valid look vector or unambiguous degree-valued transform yaw exists, world-space bones are omitted and a diagnostic is emitted rather than fabricating positions.
3. Normalized local and accumulated skeleton quaternions before composing/rotating the pose chain.
4. Rejected opcode-like bytes inside x64 getter immediates/displacements as instruction candidates.
5. Changed camera FOV resolution so it no longer blindly chooses the first plausible Unity camera. Disagreeing FOV values cause the configured vertical FOV to be used with a warning.
6. Improved faction role resolution: cop/robber classification can remain usable when an optional neutral-role getter is absent, while neutral actors remain unknown unless supported by explicit flags. Citizen maps to a neutral civilian ESP category.

## Bone mapping limits

The current semantic choices are intentionally limited to what the current dump-derived `SkeletonConfig` indices and live pose-shape checks can support:

- Head (Head1)
- Head top (Head2, optional)
- Neck
- Upper chest (Spine3)
- Chest (Spine2)
- Root/pelvis (approximate and optional)

The separate `BonesHierarchyData` payload format has not been validated. The program does not claim reliable hand, shoulder, knee or foot offsets, and does not invent those joints from neighboring array slots. `LegsIndex` is not mislabeled as pelvis.

## Telemetry and ESP review

The sender projects character root and validated semantic bones using the same camera snapshot consumed by aim. The local UDP payload includes PID, monotonically increasing frame sequence, timestamp, render dimensions, vertical FOV, entity identity, team/alive validity, role category, distance, projected points, optional bounds and health. The parser rejects malformed, stale, future-dated and out-of-range packets/values. The overlay tracks the sender session epoch so a restarted runtime may restart its sequence while delayed frames from the previous session are rejected.

Corrections made:

- Unknown alive state is no longer treated as confirmed alive or confirmed dead. Such entities render neutrally and do not receive a health bar; aim selection excludes them.
- Role categories distinguish cop, criminal, civilian and prisoner when those roles are positively resolved; unknowns remain neutral.
- A sender restart can reset sequence numbers without leaving the overlay stuck on the previous sequence.
- The overlay window API declares pointer-sized Win32 signatures for x64.
- The centered FOV guide remains **circular**. With Unity's vertical FOV and a square-pixel viewport, horizontal and vertical focal scales are equal in pixel units; an ellipse would be incorrect for this centered angular-radius guide.
- Boxes are created only from validated head/pelvis or a sufficiently extended set of projected joints. A torso-only set is not inflated into a fake full-body box.

Visibility is intentionally reported as unknown. The archive includes some visibility symbols, but no verified per-character owner link was established. The overlay does not claim line-of-sight or occlusion status.

## Automated verification

Latest local checks after these changes:

- `python -m compileall -q src python tests tools` — passed.
- `python -m pytest -q` — **198 passed** after refreshing the manifest.
- `python -m unittest discover -s tests -q` — **198 passed**.
- `python tools/audit_dump_offsets.py` — passed; 290/290 method RVAs and 22/22 TypeInfo anchors match.
- `python tools/audit_manifest.py` — passed; all 100 manifest entries match.

Portable tests cover source contracts, resolver edge cases, aim eligibility and prediction, heading/quaternion reconstruction, camera FOV consensus, telemetry parsing/session resets, ESP role/alive-state handling, and package manifest integrity.

## Not verified

- No `GameAssembly.dll` or `robrun.exe` was present in the supplied project archive. Exact live instance-field displacements therefore remain **unverified against the running game build**.
- A dump match does not prove that the running game binary is the same build. Runtime class-name checks and getter/object corroboration reduce this risk but cannot replace a live build-specific test.
- The Windows WDK compiler, signed driver load, live process attachment, and in-game frame/aim/ESP behavior have not been run in this Linux environment.
- No in-game calibration was performed for `mouse_counts_per_degree`, sample latency, prediction horizon or turn-rate settings. These must be tuned against the actual game camera sensitivity and frame rate.
- Full limb skeletons and line-of-sight/occlusion remain unresolved.

**Bottom line:** the source-level aim/ESP data path is more defensive and internally consistent after these fixes. The method/TypeInfo dump catalog is verified. The program must still attach to the exact intended game build and show successful live field/pose/camera diagnostics before any claim that its runtime field offsets or in-game aim accuracy are confirmed.
