# AIMS ORBIT — Build 1.3.1 Aim Quality Pass

Date: 2026-11-27

## Aim Assist improvements

- Added explicit target priority: balanced, closest-to-crosshair, nearest, and game-engaged. Scores normalize angular error to the active FOV and distance to maximum range; engagement only receives a priority bonus when the native AimTargetModel signal is known.
- Added configurable minimum target-lock duration to reduce flickering when similar candidates cross each other, while preserving validity/FOV rejection and sticky-target hysteresis.
- Added exact critically damped angular smoothing as the default, with exponential response retained as a selectable alternative. Turn rate remains capped as a combined yaw/pitch vector; the controller resets its state after invalid timing, target loss or activation loss.
- Classic lead now uses game-provided velocity only when the sampler has confirmed the velocity getter field was resolved. Unknown velocity is not treated as a valid zero or real motion source.

## Aim AI improvements

- Adaptive alpha-beta-gamma motion tracking now adapts velocity/acceleration gains to pose innovation quality.
- Prediction confidence now includes sample warm-up, innovation quality and time-step jitter, not only count of observations.
- Game velocity warm-up fallback is only used if `BattleCharacterModel.get_Velocity` was resolved from live getter bytes and validated on the character objects.
- Existing per-bone velocity/acceleration, teleport reset, stale-gap reset, speed/acceleration caps, bounded prediction horizon, iterative projectile interception, optional gravity compensation, and final lead clamp remain.
- Latency compensation stays 0 ms by default; it should be set only after measuring the actual end-to-end delay. Aim AI is a deterministic kinematic predictor, not a trained neural network.

## Rig and ESP consistency

- Corrected the Rig tab text to distinguish Head1, optional Head2/head-top, Neck, Spine3/upper chest, Spine2/chest and conditional Root/pelvis.
- ESP skeleton renderer now draws only supported semantic links and no longer advertises or requests left/right limbs that the current resolver does not emit.
- Legacy standalone UDP control-panel entry point now launches the main Studio; Build 1.3.1 runtime consumes saved profile JSON, not that old UDP config channel.
- Full modern visual UI redesign is intentionally deferred until the aim logic is settled, per requested priority.

## Dump/offset audit

`python tools/audit_dump_offsets.py` passed against the included raw dumps:

- AllDumpedRVA: 147,631 lines; SHA-256 `bafb1fed942d029762c640bad5fd9d23169ea81e8923972aa4ddb7f732219fdd`.
- TYPEINFO_DUMP: 32,811 lines; SHA-256 `860b04f7aa0602f821fba9fec933342a7da2583a39263f05bfabe54ed036d651`.
- Curated method RVAs: **285/285** exact symbol/value/source-line matches.
- Curated TypeInfo anchors: **21/21** exact symbol/VA/source-line matches.

The text-dump check proves the curated catalog matches the supplied dump files. It does not verify that the current installed GameAssembly.dll is the matching build. Method RVAs and TypeInfo preferred VAs are not managed instance-field offsets; field displacements continue to be inferred from live getter bytes and checked against live objects.

## Validation performed

- Python unit tests: **125 passed**.
- `compileall` for `src`, `python`, `tools`, and `tests`: passed.
- Studio Xvfb smoke test: 8 tabs built; priority/smoothing controls loaded and serialized.
- Standalone aim-runtime test modules: 22 aim-quality tests and 5 motion-estimator tests passed.
- Dump audit: 285/285 methods, 21/21 TypeInfo anchors; both source hashes match.

## Still unverified

- WDK build of `AimsOrbitGameRuntime.sys` and Windows driver runtime.
- Live target GameAssembly.dll hash/build confirmation, and live camera/roster/skeleton getters on that binary.
- Actual in-game tuning of smoothing/priority/prediction; synthetic unit and sample-frame tests do not substitute for an on-machine game session.
- Live LOS/occlusion and full limb hierarchy remain unresolved.
