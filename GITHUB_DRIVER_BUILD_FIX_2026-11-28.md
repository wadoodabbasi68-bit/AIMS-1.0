# GitHub driver build failure fix — 2026-11-28

## Root cause

The WDK compiler error at `driver/runtime/AimsOrbitGameRuntime.c:58` was caused by the protocol header declaring the shared channel structure type but not its pointer alias. The driver uses `PAIMS_RUNTIME_SHARED_CHANNEL` in its file context, function signatures, and mapped-channel cast.

## Fix

The protocol declaration now defines both names:

```c
typedef struct _AIMS_RUNTIME_SHARED_CHANNEL {
    /* ABI fields unchanged */
} AIMS_RUNTIME_SHARED_CHANNEL, *PAIMS_RUNTIME_SHARED_CHANNEL;
```

A regression test checks that the header declares the pointer alias used by the driver. The SHA-256 manifest entry was updated.

## Why the log contained many errors

The later `PAIMS_RUNTIME_FILE_CONTEXT`, member-access, and `InterlockedCompareExchange` diagnostics follow the parser losing the shared-channel type while parsing the file-context declaration. They are expected to be cascading errors from the first missing type, not evidence of dozens of independent defects.

## Validation

The source-contract Python suite is run locally after this patch. A successful local Python test run does **not** constitute a WDK build. The authoritative compiler check is to push the corrected project to GitHub and rerun **Build AIMS ORBIT Game Runtime Driver**. Confirm the workflow finishes and uploads `AIMS-ORBIT-GameRuntime-x64-Release` before using the `.sys`.
