# Build 1.2.3 — WDK compile error correction

## What caused the failure

The first real compiler errors were in `driver/runtime/include/AimsOrbitRuntimeProtocol.h` at lines 105–110. The header used C11 `_Static_assert`, but this WDK project is compiled as MSVC C using the project's default C language mode. Once the parser rejected those declarations, the later `PAIMS_RUNTIME_SHARED_CHANNEL`, file-context and function errors cascaded.

The header also included `<stdint.h>` after `ntifs.h`/`wdmsec.h`, which pulled user-mode MSVC CRT definitions into the kernel translation unit and produced the `vcruntime.h` / `_CRT_*` macro warnings.

Finally, `AimsOrbitGameRuntime.c` still asserted protocol-v1 sizes even though the Python client and protocol header had already moved to ABI v2 with 128 ranges.

## Fixes

- Use WDK-native fixed-width aliases in the kernel protocol header.
- Remove the user-mode `<stdint.h>` include and `_Static_assert` declarations from the kernel header.
- Keep ABI assertions in the driver source with WDK `C_ASSERT`.
- Correct expected x64 sizes to:
  - Registration: 32 bytes
  - Read range: 16 bytes
  - Read result: 8 bytes
  - Request: 2,096 bytes
  - Response: 66,616 bytes
  - Shared channel: 68,720 bytes
- Replace remaining standard integer casts in the driver source with WDK `LONG` / `ULONG`.

## Apply the fix to your existing GitHub repository

1. Download `AIMS_ORBIT_WDK_Compile_Fix_1.2.3.zip`.
2. Extract it.
3. Copy the included `driver` and `tests` folders over the matching folders in your local GitHub Desktop repository. Allow overwrite.
4. In GitHub Desktop, confirm the changed files include:
   - `driver/runtime/AimsOrbitGameRuntime.c`
   - `driver/runtime/include/AimsOrbitRuntimeProtocol.h`
   - `tests/test_game_runtime_contract.py`
5. Commit with message `Fix WDK protocol ABI compile errors` and click **Push origin**.
6. Open GitHub → Actions. The push to `main` changes `driver/runtime/**`, so the driver workflow should start automatically.
7. Download the `AIMS-ORBIT-GameRuntime-x64-Release` artifact if the workflow succeeds.

Do not use the earlier 1.2.2 archive for the next compile attempt.

## Validation boundary

The Python tests and C layout probe validate source contracts and structure sizes; they do not replace MSBuild. Only the GitHub Actions WDK build can confirm that the full driver source compiles.
