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
- `python -m unittest discover -s tests -v` — **140 tests passed**.
- `python tools/audit_dump_offsets.py` — passed; both dump hashes match the curated catalog, **285/285 method RVAs** and **21/21 TypeInfo anchors** match symbol, value and source line.

## Not yet validated

This review environment is Linux and does not have the Visual Studio/WDK x64 build toolchain. The `.sys` source has therefore **not** been compiled here. No driver load, kernel callback delivery, live `robrun.exe` attachment, live ESP overlay or real aim-input session is claimed. Those checks still require the documented Windows x64 WDK environment and the matching game build.

## GitHub WDK signing correction (2026-11-28)

- Corrected the `SignMode` placement in `driver/runtime/AimsOrbitGameRuntime.vcxproj`. It is now an MSBuild project property in a `PropertyGroup`, not metadata nested under `DriverSign`.
- Added `FileDigestAlgorithm=sha256` to the driver's `DriverSign` settings.
- The local build script and GitHub workflow explicitly pass `/p:SignMode=Off` during compilation so the WDK does not invoke its implicit signing task.
- The GitHub workflow performs a separate test-sign step using `signtool sign /fd SHA256`, exports the matching public `.cer`, and runs SignTool Authenticode-policy verification (`verify /pa /v`) before uploading the artifact.
- The CI signature is a temporary development/test signature, not a Microsoft production signature.
