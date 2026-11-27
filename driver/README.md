# AIMS ORBIT Ring-0 Driver Core — Build 0.8

## What the driver does

`AimsOrbitMonitor.sys` is the kernel telemetry and selected-process protection component.

- Tracks process create/exit notifications with `PsSetCreateProcessNotifyRoutineEx`.
- Tracks selected-game thread create/exit events with `PsSetCreateThreadNotifyRoutine`.
- Tracks selected-game image loads with `PsSetLoadImageNotifyRoutine`, including image base and image size.
- Registers Object Manager pre-operation callbacks for process/thread handle create and duplicate operations.
- In **Audit** mode, records the requester PID and original requested access mask without changing it.
- In **Protect** mode, removes selected high-risk access bits from new, untrusted user-mode handles to the selected target process or its threads.
- Pins the selected target by a referenced `EPROCESS` and stores the process creation FILETIME, preventing a recycled PID from being treated as the same process after selection.
- Uses a bounded 512-event queue with monotonically increasing sequence numbers and an overflow/drop counter.
- Exposes a versioned, fixed-width control contract to the AIMS ORBIT Python client.

The driver does **not** expose arbitrary process-memory read/write, injection, process-list mutation, kernel bookkeeping cleanup, or hidden device interfaces.

## Handle policy

The default policy is **Off**. Enable **Audit only** first and inspect the event stream. Protection policies affect only new handle creation/duplication requests made after the policy is enabled; handles that were already opened are not revoked.

Process protection removes these requested rights from untrusted handles to the selected game process:

- `PROCESS_TERMINATE`
- `PROCESS_CREATE_THREAD`
- `PROCESS_VM_OPERATION`, `PROCESS_VM_READ`, `PROCESS_VM_WRITE`
- `PROCESS_DUP_HANDLE`
- `PROCESS_SET_QUOTA`, `PROCESS_SET_INFORMATION`, `PROCESS_SUSPEND_RESUME`

Thread protection removes these requested rights from untrusted handles to threads owned by the selected game process:

- `THREAD_TERMINATE`, `THREAD_SUSPEND_RESUME`
- `THREAD_GET_CONTEXT`, `THREAD_SET_CONTEXT`
- `THREAD_SET_INFORMATION`, `THREAD_SET_THREAD_TOKEN`
- `THREAD_IMPERSONATE`, `THREAD_DIRECT_IMPERSONATION`

The current AIMS control-client process, the selected game process, and the system process are exempt. Kernel handles are not filtered. Protection can affect debuggers, profilers, overlays, crash handlers and other tools, so validate in a disposable test environment before enabling it for normal play.

## Object callback registration status

Object Manager callbacks are optional at startup. If `ObRegisterCallbacks` fails (for example, due to an altitude collision or because Windows reports that the callback image is not a signed kernel image), the driver remains available for process/thread/image telemetry and reports the exact NTSTATUS in `AIMS_DRIVER_STATUS.ObCallbackStatus`. Handle audit/protection commands then return `STATUS_NOT_SUPPORTED`.

The project requests `/INTEGRITYCHECK` because `PsSetCreateProcessNotifyRoutineEx` requires the driver image to carry `IMAGE_DLLCHARACTERISTICS_FORCE_INTEGRITY`; the project sets this PE characteristic through the linker. This is not a substitute for a runtime test of the actual driver image and loading path.

## Control ABI (version 0x00030000)

| IOCTL | Purpose |
|---|---|
| `IOCTL_AIMS_QUERY_STATUS` | Callback flags, target PID/create-time, queued/dropped event counts, policy and Object Manager callback status |
| `IOCTL_AIMS_SET_TARGET_PID` | Select/clear PID; optional expected process creation FILETIME detects a stale PID at selection time |
| `IOCTL_AIMS_GET_EVENTS` | Read up to 16 sequence-numbered telemetry events |
| `IOCTL_AIMS_SET_POLICY` | Set Off, Audit or Protect policy; caller becomes the trusted AIMS control client |

The device ACL permits SYSTEM and local Administrators. The device is exclusive-open, so only one user-mode telemetry client consumes the global event queue at a time.

## Build

Requirements: Visual Studio 2022 with the Windows Driver Kit, x64 toolchain.

```powershell
.\build_driver.ps1 -Configuration Release -Platform x64
# or directly:
msbuild .\driver\AimsOrbitMonitor.vcxproj /p:Configuration=Release /p:Platform=x64
```

Expected output: `bin\Release\AimsOrbitMonitor.sys`.

## Run and verify

1. Load the driver using the selected development loader.
2. Start Aim Assist Studio as Administrator.
3. Open **Kernel Monitor** and select **Connect device**.
4. Select a game process and press **Monitor PID**. The client sends the process creation time when available; the driver then pins the exact `EPROCESS` instance.
5. Use **Audit only** first. Read events and verify source PID/access masks.
6. Enable **Protect process** or **Protect process + threads** only in a controlled test session.

CLI:

```powershell
py .\tools\aims_driver_monitor.py status
py .\tools\aims_driver_monitor.py target <PID>
py .\tools\aims_driver_monitor.py policy audit
py .\tools\aims_driver_monitor.py watch
py .\tools\aims_driver_monitor.py policy protect-process
py .\tools\aims_driver_monitor.py policy off
py .\tools\aims_driver_monitor.py target 0
```

## Validation status

Python wire-contract tests and source-contract tests run on non-Windows hosts. The WDM source still requires compilation with the installed WDK and runtime testing in a disposable Windows VM. Verify callback registration flags/status, process lifecycle, image base/size, handle auditing and each protection policy before relying on enforcement.
