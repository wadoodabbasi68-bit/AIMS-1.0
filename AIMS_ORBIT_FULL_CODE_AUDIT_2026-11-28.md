# AIMS ORBIT v1.3.1 — Full Source Audit

Audit date: 2026-11-28  
Scope: the supplied AIMS ORBIT v1.3.1 project tree, runtime driver, protocol header, Python app/runtime, ESP telemetry/overlay, dump catalog, tests, and GitHub Actions build workflow. RRTools and Sharedmem were treated as architectural references, not build dependencies.

## Fixes included

1. **Protocol/header consistency:** retained the required `PAIMS_RUNTIME_SHARED_CHANNEL` typedef in the kernel ABI header and added a CI preflight that checks the exact root-relative header, source include, commit SHA, and header SHA-256 before MSBuild starts. This makes stale or incorrectly nested repository contents fail early with a clear message.
2. **Kernel file-context lifetime:** added an I/O remove lock so cleanup waits for in-flight IOCTLs before freeing the per-file context; added a fast mutex to serialize channel register, unregister, and cleanup transitions.
3. **Game process replacement:** when a new `robrun.exe` becomes the selected process, the driver clears the prior GameAssembly candidate and attached target and releases each owned process reference. The image-load callback rechecks the currently selected process while holding the game-state lock.
4. **Request integrity:** the driver copies the shared request into kernel-owned storage before validating and processing it; the batch reader consumes that snapshot rather than re-reading writable user pages.
5. **Sampler lifecycle:** a stop request no longer reports the sampler as fully stopped while its worker is still alive. The worker owns UDP socket cleanup in its `finally` block.
6. **UI teardown/reconnect:** detach returns an explicit success/failure result. App shutdown, reconnect, manual attach, and channel unload wait for the background auto-attach worker before closing resources it may still own. Sampler stop polling is kept short (250 ms) so the UI remains responsive while cleanup retries.
7. **Auto-attach identity:** the app selects the process/module tuple reported by the driver (PID, module base, and module size), rather than assuming the first enumerated `robrun.exe` is the one the driver observed.
8. **Symbol database path:** `open_database()` resolves the current `DB_PATH` at call time, so tests and alternate database locations do not silently keep a path captured at import time.
9. **CI build checks:** workflow runs the full stdlib unittest suite, Python compileall, dump audit, WDK build, explicit SHA-256 test signing, and signature verification. It prints the commit and header hash. Actions were updated to Node 24-compatible releases.

## Local verification results

- `python -m unittest discover -s tests -v`: **200 passed** after the Windows checkout line-ending and manifest-generation fixes.
- Repeated the full 200-test suite in a Git clone configured with `core.autocrlf=true`; all tests passed there too.
- `python -m compileall -q src tools python tests`: passed.
- `python src/aims_orbit_core.py --self-test`: passed; 180,442 dump records (147,631 RVA and 32,811 TypeInfo records).
- `python tools/audit_dump_offsets.py`: passed; dump hashes match catalog, 290/290 curated method RVAs and 22/22 TypeInfo anchors match.
- MSBuild project XML and `Directory.Build.props`: parsed successfully.
- GitHub Actions workflow YAML: parsed successfully.
- ABI layout checks: register request 32 bytes, range 16 bytes, read result 8 bytes, request 2,096 bytes, response 66,616 bytes, shared channel 68,720 bytes.
- Native-launcher SHA-256 manifest: **103/103 project files verified**. `.gitattributes` now enforces LF checkout for hashed text files, both raw dump files and their catalog SHA-256 metadata are normalized consistently, and the dump audit report is generated deterministically before manifest creation. The manifest test and CI preflight enforce the policy.
- Shared-channel client close now serializes with active request/response operations; a regression test covers the teardown lock.

## Coverage and limits

The recorded Python coverage report is 41% overall. Several Windows/live-path components remain lightly exercised by portable tests (the Studio UI, external runtime sampler, and Win32 ESP overlay in particular). Passing tests therefore do not mean every UI branch or live process-memory path has been exercised.

## Not verified here

- **No Windows WDK/MSBuild execution was available in this Linux environment.** The `.sys` has not been compiled here. Native Win32 C++ targets and the legacy monitor driver also have not been compiled here. The next GitHub Actions WDK run is the authoritative runtime-driver compiler check.
- No live Windows driver load, test-signing boot configuration, or actual `robrun.exe`/`GameAssembly.dll` session was available. Driver stability and in-game data accuracy therefore remain subject to Windows integration testing.
- Dump audit confirms method RVAs and TypeInfo anchors, not every runtime instance-field displacement. Those are resolved dynamically and still need live-build validation.
- Aim/ESP output and the game's current camera, roster, and bone layouts were not live-tested. The test suite covers logic/contracts and offline fixtures only.

## Windows checkout manifest failure (additional fix)

The supplied GitHub Actions log showed 99 raw-file SHA-256 mismatches during the manifest test. This was a line-ending portability problem, not 99 independent source corruptions: Git for Windows can convert LF text files to CRLF when `core.autocrlf` is enabled, while the native launcher manifest hashes raw bytes. The project now includes `.gitattributes` with `* text=auto eol=lf`, canonical LF dump files, updated dump-file hashes in the symbol catalog, and a refreshed deterministic dump audit report. The workflow checks the effective `eol=lf` attributes before running tests. A fresh clone simulation with `core.autocrlf=true` verified 103/103 manifest entries and passed all 200 tests.

## Build workflow behaviour

The workflow first verifies that the repository root contains the expected project and protocol header. If the old header is present, it stops before MSBuild and prints a targeted error. It then runs tests and dump checks, builds `AimsOrbitGameRuntime.sys` with implicit WDK signing disabled, signs the image with a generated CI test certificate using `/fd SHA256`, verifies the embedded signature, and uploads the driver, public `.cer`, PDB (when emitted), and report.

The generated certificate is a **test certificate**, not a production Microsoft signature. The certificate included in the artifact must match the `.sys` from that exact workflow run.
