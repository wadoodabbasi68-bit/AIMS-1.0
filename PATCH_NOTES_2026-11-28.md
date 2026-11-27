# AIMS ORBIT v1.3.1 — Review and Patch Notes

**Date:** 2026-11-28  
**Baseline:** User-supplied AIMS ORBIT v1.3.1  
**Reviewed inputs:** AIMS ORBIT source and Markdown notes, RRTool_Public_NoKey, Sharedmem Driver, `AllDumpedRVA.txt`, and `TYPEINFO_DUMP.txt`.

## Changes applied

### Kernel runtime driver

- The shared-memory request is copied into a kernel-owned `AIMS_RUNTIME_REQUEST` snapshot before command dispatch or read-range validation. The batch reader consumes only that snapshot. This prevents a caller changing a writable request field after validation from changing the address, length, or data offset subsequently used by the driver.
- The `GameAssembly.dll` image-load candidate is rechecked against the currently tracked `robrun.exe` process while holding the same game-state spin lock used by process-exit cleanup. A delayed image callback can no longer install a candidate after the tracked process has already been cleared or replaced.
- The driver remains read-only and bounded: 128 descriptors, up to 4 KiB each, with a 64 KiB aggregate ceiling.

### Studio and ESP

- The ESP overlay now declares explicit pointer-safe Win32 API signatures. This avoids default `ctypes` integer marshalling for HWND values on 64-bit Windows and checks `ClientToScreen` success before using the window position.
- Studio now tracks the PID bound to its overlay process. When a new `robrun.exe` instance is attached, the old PID-filtered overlay is stopped and relaunched for the new PID.
- An unexpected external-runtime failure now triggers one reconnect cycle: stop the old loop, release its session/channel, then restart automatic driver connection and game discovery.
- The runtime's terminal “stopped” notification no longer erases the earlier failure detail. A new run clears the old diagnostic.

### Documentation

- Corrected two stale research-note references from the old 16-descriptor batch limit to ABI v2's current 128-descriptor limit.
- Updated the runtime driver README with the request-snapshot and image-callback race protections.

## Aim, offsets, and telemetry review

- The current AimEngine and sampling path were reviewed with the existing regression suite. No guessed field offsets or unverified limb-bone indices were added.
- The verified semantic bone choices remain Head1, optional Head2, Neck, Spine3/upper chest, Spine2/chest, and Root only when its live geometry validates.
- Live line-of-sight/visibility remains explicitly unknown until the owning-object relationship is validated; the UI must not present this as confirmed visibility.
- The aim output remains foreground-gated and activation-key-gated. The runtime uses relative mouse input; it does not call the game's `PlayerRotationInputModel.SetRotation` method or write to the game process.
- The legacy `AimsOrbitMonitor.sys` was reviewed as a separate process/thread/image and handle-monitoring component. It is not the GameAssembly data driver. No monitor-driver source change was made because no confirmed defect was established in the inspected paths.

## RRTool and Sharedmem comparison

- RRTool's default WmPort path and its alternate `SINGLE_BUILD` shared-memory description are not the same transport; the source notes preserve that distinction.
- Sharedmem and RRTool contain broader operations such as write, allocation, PEB/region queries and thread-context support. These were not transplanted into AIMS. AIMS retains its own MDL-pinned, event-signalled, single-request mailbox and bounded read-only runtime interface.

## Validation performed

- `python -m compileall -q src tools python tests` — passed.
- `python -m unittest discover -s tests -v` — **165 tests passed**.
- `python tools/audit_dump_offsets.py` — passed; both dump hashes match the curated catalog, **285/285 method RVAs** and **21/21 TypeInfo anchors** match symbol, value and source line.

## Not yet validated

This review environment is Linux and does not have the Visual Studio/WDK x64 build toolchain. The `.sys` source has therefore **not** been compiled here. No driver load, kernel callback delivery, live `robrun.exe` attachment, live ESP overlay or real aim-input session is claimed. Those checks still require the documented Windows x64 WDK environment and the matching game build.

## GitHub WDK signing correction (2026-11-28)

- Corrected the `SignMode` placement in `driver/runtime/AimsOrbitGameRuntime.vcxproj`. It is now an MSBuild project property in a `PropertyGroup`, not metadata nested under `DriverSign`.
- Added `FileDigestAlgorithm=sha256` to the driver's `DriverSign` settings.
- The local build script and GitHub workflow explicitly pass `/p:SignMode=Off` during compilation so the WDK does not invoke its implicit signing task.
- The GitHub workflow performs a separate test-sign step using `signtool sign /fd SHA256`, exports the matching public `.cer`, and runs SignTool Authenticode-policy verification (`verify /pa /v`) before uploading the artifact.
- The CI signature is a temporary development/test signature, not a Microsoft production signature.


## Follow-up compile correction — shared-channel pointer alias

The previous signing-fix ZIP did not include the pointer-alias change even though the standalone patch did. This caused the repeated MSVC errors at `AimsOrbitGameRuntime.c(58)` and the downstream parser errors. The authoritative protocol declaration in `driver/runtime/include/AimsOrbitRuntimeProtocol.h` now declares both `AIMS_RUNTIME_SHARED_CHANNEL` and `PAIMS_RUNTIME_SHARED_CHANNEL`. A regression test asserts that the alias is present because the driver file context uses it. This is a source-level correction; only the next Windows WDK Actions run can confirm compilation.


## Full source audit additions (2026-11-28)

- Added remove-lock and fast-mutex protection for per-file driver channel lifetime and concurrent register/unregister/cleanup transitions.
- Cleared prior process, GameAssembly candidate, and target references when a new robrun.exe is selected.
- Made app detach return explicit success/failure and coordinated sampler/auto-attach shutdown before releasing runtime resources.
- Matched auto-attach selection to the exact PID/base/size reported by the driver.
- Added workflow preflight for the actual header/source pair and commit/header hashes.
- Fixed symbol database path resolution to use the current configured DB path at call time.
- Expanded automated regression coverage to 163 passing tests.
- See `AIMS_ORBIT_FULL_CODE_AUDIT_2026-11-28.md` for validation scope and outstanding Windows/live-game checks.


## Final full-source audit follow-up — 2026-11-28

- Serialized `SharedMemoryRuntimeChannel.close()` with in-flight `_send()` operations so unregister/handle/buffer teardown cannot race an outstanding request. Added a concurrency regression test.
- Found and repaired 10 stale entries in `manifest.sha256`. Added `tools/audit_manifest.py` to regenerate or verify the native launcher's SHA-256 manifest, plus a regression test.
- Added the manifest verification to GitHub Actions and the Windows package build check, preventing an updated source tree from being shipped with a stale integrity manifest.
- Current regression suite: **165 tests passed**.
