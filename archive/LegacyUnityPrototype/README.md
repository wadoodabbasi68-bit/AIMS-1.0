# AIMS ORBIT Unity feature integration (Build 1.0)

This folder contains the game-side adapter for the Aim Assist, Aim AI and ESP UI. It runs in the Unity player and uses live `Transform` references owned by the game. The Python app remains the external control panel and ESP renderer.

## Components

- `AimsAimContracts.cs`: `IAimsAimSink`, `AimsAimProfile`, and semantic `AimsBoneBinding` contracts.
- `AimsTargetCharacter.cs`: per-character registry, rig mapping, game-state/telemetry fields, and per-bone motion history.
- `AimsAimAssistController.cs`: frame-driven candidate filtering, FOV, range, acquisition mode, optional LOS, sticky target, classic prediction, Aim AI prediction, smoothing and turn-rate cap. It sends yaw/pitch deltas through the game's `IAimsAimSink`.
- `AimsGameTelemetryBridge.cs`: receives settings on loopback UDP port **38632** and publishes projected ESP telemetry on loopback UDP port **38631**.

## Unity setup

1. Copy all four `.cs` files into your game's Unity project under `Assets/AimsOrbit/`.
2. Add `AimsTargetCharacter` to each character prefab that should be available to the feature. Assign its `Animator` and `rigRoot`. Humanoid rigs resolve standard bones from `Animator`; Generic rigs should use explicit Transform fields or `customBones`. Name-based discovery is only a fallback and deliberately rejects ambiguous matches.
3. Feed authoritative state from the game's character model. `SetGameState(enemy, alive, engaged)` updates targeting eligibility. `SetTelemetryState(id, name, enemy, alive, engaged, visible, healthAvailable, health, maxHealth)` updates identity, team, visibility and optional health for ESP. Call these from your own model/controller when values change.
4. Add `AimsAimAssistController` to the local player/camera object. Assign `aimCamera` and implement `IAimsAimSink` on the component that owns the game's normal aim/camera input. Assign that component to `aimSinkBehaviour`. The sink receives degrees (`x=yaw`, `y=pitch`) and should merge the correction into your game's normal camera-input pipeline. When aim is enabled, the controller rejects the config if no sink is assigned. Direct pivot rotation is disabled by default.
5. Add `AimsGameTelemetryBridge` to one active scene object. Assign the gameplay camera and the `AimsAimAssistController`. Keep the ports at 38631/38632 unless you also change the Python side. It sends at 60 Hz by default and clamps the configured rate to 5-120 Hz.
6. If your project uses Unity's legacy Input Manager (or Active Input Handling = Both), the UI's KeyCode binding works directly. For a project using only the new Input System/custom controls, enable `useExternalActivationInput` on `AimsAimAssistController` and call `SetExternalActivationState(isPressed)` from your Input Action callback. The component handles hold/toggle semantics.
7. Build/run the Unity game. Start AIMS ORBIT Studio, select the process with the current `GameAssembly.dll` in **Live Game**, then open **Aim Assist**, **Aim AI** or **ESP** and press **APPLY SETTINGS TO GAME**. A successful config ACK confirms the Unity bridge accepted the aim profile; if aim is enabled, it also requires a valid sink.
8. Press **LAUNCH EXTERNAL OVERLAY** in ESP. The overlay filters telemetry by the selected game PID, follows that process's largest visible window, and renders the current ESP profile. It is a Windows-only transparent, click-through overlay.

## Aim modes

### Classic

Uses the currently selected semantic bone's live world position. Optional `Motion Lead` uses the character-root velocity estimate. It still applies FOV, proximity/acquisition, max range, LOS, sticky lock, smoothing and maximum turn rate.

### Aim AI

The current Aim AI v1 is a deterministic per-bone motion predictor, not a trained ML model. It samples the selected live `Transform` after animation, estimates filtered velocity and acceleration from successive positions, then predicts:

`predicted = current + velocity * t + 0.5 * acceleration * t^2 * acceleration_weight`

The lead is capped by `AI Maximum Prediction Lead`. It is recalculated each frame for eligible candidates. This is a kinematic predictor; the UI exposes prediction horizon, acceleration contribution, velocity smoothing and maximum lead.

## ESP features

The telemetry bridge projects live bone Transform positions and sends entity ID/name/team/alive/visibility/distance/bounds/bones and optional health. The overlay provides 2D boxes, outline-halo effect, skeleton lines, names, distance, health bars (only when the game supplies health), tracers, FOV ring and allies toggle.

`Glow / outline halo` currently means layered outline strokes in the external overlay, not a Unity material or post-processing shader. True shader glow would require a renderer feature in the game.

## Dump references

The app loads `research/aim_runtime_symbols.json`, generated from the supplied current `AllDumpedRVA.txt` and `TYPEINFO_DUMP.txt`. Relevant method RVAs include:

| Symbol | RVA |
|---|---:|
| `BattleCharacterModel.get_SkeletonModel` | `0x926CA0` |
| `BattleCharacterModel.get_SkeletonAnimationModel` | `0x926D30` |
| `SkeletonModel.GetBoneData` | `0x48C0760` |
| `SkeletonModel.GetBonesData` | `0x48C09E0` |
| `SkeletonModel.GetLocalPositionOrientation` | `0x48C0B60` |
| `SkeletonAnimationModel.GetSkeletonWorldOrientation` | `0x48BF4E0` |
| `PlayerSkeletonUpdater.Update` | `0xA97A50` |
| `BattleCameraModel.get_Position` | `0x97E9F0` |
| `BattleCameraModel.get_Forward` | `0xAB73E0` |
| `PlayerRotationInputModel.SetRotation` | `0xC51850` |

These are **method RVAs**, not bone indices or managed instance-field offsets. The game-side adapter deliberately resolves live Unity `Transform` references rather than treating a method RVA as a bone address. The values are retained as current-build research/cross-check references; they are not directly called by these Unity components.

## Important integration requirements

- The code cannot infer your game-specific enemy/team/life state without being fed by your authoritative game model.
- Health bars require the game to call `SetTelemetryState` with current health values.
- The `visible` ESP color requires your game to supply a real visibility/occlusion result. Aim LOS is separately checked by the controller's configured physics raycast mask.
- Every target prefab must have a valid semantic rig mapping. The status/debug UI does not invent a missing Head/Neck/Chest bone.
- The actual in-game camera response depends on your `IAimsAimSink` implementation. The UI receives an ACK only when the enabled aim profile has a sink.
- This environment cannot compile Unity C# against your exact Unity version or execute your game. Run the integration in a private build and inspect the Unity console before enabling aim.
