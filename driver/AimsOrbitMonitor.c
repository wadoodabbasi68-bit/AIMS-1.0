/*
 * AIMS ORBIT Ring-0 anti-cheat telemetry and target-handle protection core.
 *
 * Kernel callbacks:
 *  - process create/exit;
 *  - target process thread create/exit;
 *  - target process image/module loads;
 *  - process/thread handle create and duplicate auditing;
 *  - optional, explicit access-right filtering for the selected game process.
 *
 * This driver does not expose arbitrary process memory read/write, code injection,
 * process-list mutation, kernel bookkeeping cleanup, or hidden device interfaces.
 */
#include <ntifs.h>
#include <wdmsec.h>
#include <ntstrsafe.h>
#include "include/AimsOrbitIoctl.h"

#pragma comment(lib, "Wdmsec.lib")

#define AIMS_DEVICE_NAME       L"\\Device\\AimsOrbitMonitor"
#define AIMS_DOS_NAME          L"\\DosDevices\\AimsOrbitMonitor"
#define AIMS_EVENT_CAPACITY    512
#define AIMS_OB_ALTITUDE       L"385200.731"

C_ASSERT(sizeof(AIMS_DRIVER_STATUS) == 48);
C_ASSERT(sizeof(AIMS_SET_TARGET_PID) == 16);
C_ASSERT(sizeof(AIMS_SET_POLICY) == 8);
C_ASSERT(sizeof(AIMS_RUNTIME_EVENT) == 592);
C_ASSERT(FIELD_OFFSET(AIMS_EVENT_BATCH, Events) == 8);

static const GUID GUID_DEVCLASS_AIMS_ORBIT =
{ 0x4d2a1a72, 0x6bd8, 0x4b91, { 0x9f, 0x2c, 0x55, 0x31, 0xa2, 0x70, 0x41, 0x08 } };

static PDEVICE_OBJECT g_DeviceObject = NULL;
static UNICODE_STRING g_DosName;
static KSPIN_LOCK g_EventLock;
static EX_PUSH_LOCK g_TargetLock;
static AIMS_RUNTIME_EVENT g_Events[AIMS_EVENT_CAPACITY];
static ULONGLONG g_ReadSequence = 0;
static ULONGLONG g_WriteSequence = 0;
static volatile LONG g_DroppedEvents = 0;
static ULONG g_TargetPid = 0;
static ULONGLONG g_TargetCreateTime = 0;
static PEPROCESS g_TargetProcess = NULL;       /* one retained object reference */
static PEPROCESS g_ControllerProcess = NULL;    /* trusted AIMS control client */
static volatile LONG g_PolicyFlags = 0;
static BOOLEAN g_ProcessNotifyRegistered = FALSE;
static BOOLEAN g_ThreadNotifyRegistered = FALSE;
static BOOLEAN g_ImageNotifyRegistered = FALSE;
static PVOID g_ObRegistrationHandle = NULL;
static NTSTATUS g_ObCallbackStatus = STATUS_NOT_SUPPORTED;

static VOID AimsTargetLockShared(VOID)
{
    KeEnterCriticalRegion();
    ExAcquirePushLockShared(&g_TargetLock);
}

static VOID AimsTargetUnlockShared(VOID)
{
    ExReleasePushLockShared(&g_TargetLock);
    KeLeaveCriticalRegion();
}

static VOID AimsTargetLockExclusive(VOID)
{
    KeEnterCriticalRegion();
    ExAcquirePushLockExclusive(&g_TargetLock);
}

static VOID AimsTargetUnlockExclusive(VOID)
{
    ExReleasePushLockExclusive(&g_TargetLock);
    KeLeaveCriticalRegion();
}

static ULONG AimsGetTargetPid(VOID)
{
    ULONG pid;
    AimsTargetLockShared();
    pid = g_TargetPid;
    AimsTargetUnlockShared();
    return pid;
}

static ULONGLONG AimsGetTargetCreateTime(VOID)
{
    ULONGLONG createTime;
    AimsTargetLockShared();
    createTime = g_TargetCreateTime;
    AimsTargetUnlockShared();
    return createTime;
}

static BOOLEAN AimsIsTargetProcess(_In_ PEPROCESS Process)
{
    BOOLEAN match;
    AimsTargetLockShared();
    match = (g_TargetProcess == Process && Process != NULL);
    AimsTargetUnlockShared();
    return match;
}

static BOOLEAN AimsIsTrustedRequestor(_In_ PEPROCESS Requestor)
{
    BOOLEAN trusted;
    AimsTargetLockShared();
    trusted = (Requestor == g_ControllerProcess || Requestor == g_TargetProcess ||
               Requestor == PsInitialSystemProcess);
    AimsTargetUnlockShared();
    return trusted;
}

static VOID AimsCopyImageName(
    _Out_writes_(AIMS_MAX_IMAGE_CHARS) PUSHORT Destination,
    _In_opt_ PCUNICODE_STRING Source)
{
    USHORT bytes;
    if (Destination == NULL) return;
    RtlZeroMemory(Destination, AIMS_MAX_IMAGE_CHARS * sizeof(WCHAR));
    if (Source == NULL || Source->Buffer == NULL || Source->Length == 0) return;
    bytes = Source->Length;
    if (bytes > (AIMS_MAX_IMAGE_CHARS - 1) * sizeof(WCHAR))
        bytes = (AIMS_MAX_IMAGE_CHARS - 1) * sizeof(WCHAR);
    bytes &= ~((USHORT)sizeof(WCHAR) - 1);
    RtlCopyMemory(Destination, Source->Buffer, bytes);
}

/* Caller prepares/copies the event at PASSIVE_LEVEL before entering this spin lock. */
static VOID AimsRecordEvent(_In_ const AIMS_RUNTIME_EVENT* Source)
{
    KIRQL oldIrql;
    ULONGLONG sequence;
    AIMS_RUNTIME_EVENT eventCopy;
    AIMS_RUNTIME_EVENT* slot;

    RtlCopyMemory(&eventCopy, Source, sizeof(eventCopy));
    eventCopy.Timestamp = KeQueryInterruptTime();

    KeAcquireSpinLock(&g_EventLock, &oldIrql);
    if (g_WriteSequence - g_ReadSequence >= AIMS_EVENT_CAPACITY) {
        ++g_ReadSequence;
        InterlockedIncrement(&g_DroppedEvents);
    }
    sequence = ++g_WriteSequence;
    eventCopy.Sequence = sequence;
    slot = &g_Events[(sequence - 1) % AIMS_EVENT_CAPACITY];
    RtlCopyMemory(slot, &eventCopy, sizeof(*slot));
    KeReleaseSpinLock(&g_EventLock, oldIrql);
}

static NTSTATUS AimsSetTargetPid(
    _In_ ULONG ProcessId,
    _In_ ULONGLONG ExpectedCreateTime)
{
    PEPROCESS nextProcess = NULL;
    PEPROCESS oldProcess;
    NTSTATUS status = STATUS_SUCCESS;
    ULONGLONG actualCreateTime = 0;
    AIMS_RUNTIME_EVENT event;

    if (ProcessId != 0) {
        status = PsLookupProcessByProcessId(ULongToHandle(ProcessId), &nextProcess);
        if (!NT_SUCCESS(status)) return status;
        actualCreateTime = (ULONGLONG)PsGetProcessCreateTimeQuadPart(nextProcess);
        if (ExpectedCreateTime != 0 && actualCreateTime != ExpectedCreateTime) {
            ObDereferenceObject(nextProcess);
            return STATUS_REVISION_MISMATCH;
        }
    }

    AimsTargetLockExclusive();
    oldProcess = g_TargetProcess;
    g_TargetProcess = nextProcess; /* keep PsLookupProcessByProcessId reference */
    g_TargetPid = ProcessId;
    g_TargetCreateTime = actualCreateTime;
    AimsTargetUnlockExclusive();

    if (oldProcess != NULL) ObDereferenceObject(oldProcess);

    RtlZeroMemory(&event, sizeof(event));
    event.Type = ProcessId != 0 ? AimsEventTargetSelected : AimsEventTargetCleared;
    event.ProcessId = ProcessId;
    AimsRecordEvent(&event);
    return STATUS_SUCCESS;
}

static NTSTATUS AimsSetPolicy(_In_ ULONG Flags, _In_ PEPROCESS Controller)
{
    PEPROCESS nextController = NULL;
    PEPROCESS oldController;
    if ((Flags & ~AIMS_POLICY_VALID_MASK) != 0) return STATUS_INVALID_PARAMETER;
    if (Flags != 0 && g_ObRegistrationHandle == NULL) return STATUS_NOT_SUPPORTED;

    if (Flags != 0) {
        if (Controller == NULL) return STATUS_INVALID_PARAMETER;
        ObReferenceObject(Controller);
        nextController = Controller;
    }

    AimsTargetLockExclusive();
    oldController = g_ControllerProcess;
    g_ControllerProcess = nextController;
    InterlockedExchange(&g_PolicyFlags, (LONG)Flags);
    AimsTargetUnlockExclusive();

    if (oldController != NULL) ObDereferenceObject(oldController);
    return STATUS_SUCCESS;
}

static VOID AimsProcessNotify(
    _Inout_ PEPROCESS Process,
    _In_ HANDLE ProcessId,
    _Inout_opt_ PPS_CREATE_NOTIFY_INFO CreateInfo)
{
    ULONG pid = HandleToULong(ProcessId);
    ULONG targetPid = AimsGetTargetPid();
    AIMS_RUNTIME_EVENT event;
    PEPROCESS oldTarget = NULL;
    PEPROCESS oldController = NULL;
    BOOLEAN wasTarget = FALSE;

    if (CreateInfo != NULL) {
        ULONG parentPid = HandleToULong(CreateInfo->ParentProcessId);
        if (pid == targetPid || (targetPid != 0 && parentPid == targetPid)) {
            RtlZeroMemory(&event, sizeof(event));
            event.Type = AimsEventProcessCreated;
            event.ProcessId = pid;
            event.ParentProcessId = parentPid;
            AimsCopyImageName(event.ImageName, CreateInfo->ImageFileName);
            AimsRecordEvent(&event);
        }
        return;
    }

    AimsTargetLockExclusive();
    if (g_TargetProcess == Process) {
        oldTarget = g_TargetProcess;
        g_TargetProcess = NULL;
        g_TargetPid = 0;
        g_TargetCreateTime = 0;
        InterlockedExchange(&g_PolicyFlags, 0);
        wasTarget = TRUE;
    }
    if (g_ControllerProcess == Process) {
        oldController = g_ControllerProcess;
        g_ControllerProcess = NULL;
        InterlockedExchange(&g_PolicyFlags, 0);
    }
    AimsTargetUnlockExclusive();

    if (wasTarget) {
        RtlZeroMemory(&event, sizeof(event));
        event.Type = AimsEventProcessExited;
        event.ProcessId = pid;
        AimsRecordEvent(&event);
    }
    if (oldTarget != NULL) ObDereferenceObject(oldTarget);
    if (oldController != NULL) ObDereferenceObject(oldController);
}

static VOID AimsThreadNotify(_In_ HANDLE ProcessId, _In_ HANDLE ThreadId, _In_ BOOLEAN Create)
{
    PEPROCESS process = NULL;
    AIMS_RUNTIME_EVENT event;
    if (AimsGetTargetPid() == 0) return;
    if (!NT_SUCCESS(PsLookupProcessByProcessId(ProcessId, &process))) return;
    if (AimsIsTargetProcess(process)) {
        RtlZeroMemory(&event, sizeof(event));
        event.Type = Create ? AimsEventThreadCreated : AimsEventThreadExited;
        event.ProcessId = HandleToULong(ProcessId);
        event.ThreadId = HandleToULong(ThreadId);
        AimsRecordEvent(&event);
    }
    ObDereferenceObject(process);
}

static VOID AimsImageNotify(
    _In_opt_ PUNICODE_STRING FullImageName,
    _In_ HANDLE ProcessId,
    _In_ PIMAGE_INFO ImageInfo)
{
    PEPROCESS process = NULL;
    AIMS_RUNTIME_EVENT event;
    if (AimsGetTargetPid() == 0) return;
    if (!NT_SUCCESS(PsLookupProcessByProcessId(ProcessId, &process))) return;
    if (AimsIsTargetProcess(process)) {
        RtlZeroMemory(&event, sizeof(event));
        event.Type = AimsEventImageLoaded;
        event.ProcessId = HandleToULong(ProcessId);
        if (ImageInfo != NULL) {
            event.ImageBase = (ULONGLONG)(ULONG_PTR)ImageInfo->ImageBase;
            event.ImageSize = (ULONGLONG)ImageInfo->ImageSize;
        }
        AimsCopyImageName(event.ImageName, FullImageName);
        AimsRecordEvent(&event);
    }
    ObDereferenceObject(process);
}

static OB_PREOP_CALLBACK_STATUS AimsObPreOperation(_In_ PVOID RegistrationContext,
                                                   _Inout_ POB_PRE_OPERATION_INFORMATION Info)
{
    PEPROCESS targetProcess = NULL;
    PETHREAD targetThread = NULL;
    PEPROCESS requestor = PsGetCurrentProcess();
    ULONG threadId = 0;
    ULONG policy = (ULONG)InterlockedCompareExchange(&g_PolicyFlags, 0, 0);
    ULONG objectKind = 0;
    ACCESS_MASK* desiredAccess = NULL;
    ACCESS_MASK originalAccess = 0;
    ACCESS_MASK blockedAccess = 0;
    ULONG eventType = 0;
    ULONG eventFlags = 0;
    AIMS_RUNTIME_EVENT event;
    BOOLEAN trusted;
    UNREFERENCED_PARAMETER(RegistrationContext);

    if (Info == NULL || Info->KernelHandle) return OB_PREOP_SUCCESS;

    if (Info->ObjectType == *PsProcessType) {
        targetProcess = (PEPROCESS)Info->Object;
        objectKind = AIMS_OBJECT_PROCESS;
        eventType = AimsEventProcessHandle;
        if (Info->Operation == OB_OPERATION_HANDLE_CREATE) {
            desiredAccess = &Info->Parameters->CreateHandleInformation.DesiredAccess;
            originalAccess = Info->Parameters->CreateHandleInformation.OriginalDesiredAccess;
        } else if (Info->Operation == OB_OPERATION_HANDLE_DUPLICATE) {
            desiredAccess = &Info->Parameters->DuplicateHandleInformation.DesiredAccess;
            originalAccess = Info->Parameters->DuplicateHandleInformation.OriginalDesiredAccess;
        }
        if ((policy & AIMS_POLICY_AUDIT_PROCESS_HANDLES) == 0 &&
            (policy & AIMS_POLICY_PROTECT_PROCESS_HANDLES) == 0) return OB_PREOP_SUCCESS;
    } else if (Info->ObjectType == *PsThreadType) {
        targetThread = (PETHREAD)Info->Object;
        targetProcess = IoThreadToProcess(targetThread);
        threadId = HandleToULong(PsGetThreadId(targetThread));
        objectKind = AIMS_OBJECT_THREAD;
        eventType = AimsEventThreadHandle;
        if (Info->Operation == OB_OPERATION_HANDLE_CREATE) {
            desiredAccess = &Info->Parameters->CreateHandleInformation.DesiredAccess;
            originalAccess = Info->Parameters->CreateHandleInformation.OriginalDesiredAccess;
        } else if (Info->Operation == OB_OPERATION_HANDLE_DUPLICATE) {
            desiredAccess = &Info->Parameters->DuplicateHandleInformation.DesiredAccess;
            originalAccess = Info->Parameters->DuplicateHandleInformation.OriginalDesiredAccess;
        }
        if ((policy & AIMS_POLICY_AUDIT_THREAD_HANDLES) == 0 &&
            (policy & AIMS_POLICY_PROTECT_THREAD_HANDLES) == 0) return OB_PREOP_SUCCESS;
    } else {
        return OB_PREOP_SUCCESS;
    }

    if (targetProcess == NULL || desiredAccess == NULL || !AimsIsTargetProcess(targetProcess))
        return OB_PREOP_SUCCESS;

    trusted = AimsIsTrustedRequestor(requestor);
    if (trusted) eventFlags |= AIMS_EVENT_FLAG_TRUSTED_REQUESTOR;

    if (!trusted) {
        if (objectKind == AIMS_OBJECT_PROCESS &&
            (policy & AIMS_POLICY_PROTECT_PROCESS_HANDLES) != 0) {
            blockedAccess = PROCESS_TERMINATE | PROCESS_CREATE_THREAD | PROCESS_VM_OPERATION |
                            PROCESS_VM_READ | PROCESS_VM_WRITE | PROCESS_DUP_HANDLE |
                            PROCESS_SET_QUOTA | PROCESS_SET_INFORMATION | PROCESS_SUSPEND_RESUME;
        } else if (objectKind == AIMS_OBJECT_THREAD &&
                   (policy & AIMS_POLICY_PROTECT_THREAD_HANDLES) != 0) {
            blockedAccess = THREAD_TERMINATE | THREAD_SUSPEND_RESUME | THREAD_GET_CONTEXT |
                            THREAD_SET_CONTEXT | THREAD_SET_INFORMATION | THREAD_SET_THREAD_TOKEN |
                            THREAD_IMPERSONATE | THREAD_DIRECT_IMPERSONATION;
        }
    }

    if (blockedAccess != 0) {
        ACCESS_MASK before = *desiredAccess;
        *desiredAccess &= ~blockedAccess;
        if (*desiredAccess != before) eventFlags |= AIMS_EVENT_FLAG_PROTECTION_APPLIED;
    }

    RtlZeroMemory(&event, sizeof(event));
    event.Type = eventType;
    event.ProcessId = HandleToULong(PsGetProcessId(targetProcess));
    event.ThreadId = threadId;
    event.SourceProcessId = HandleToULong(PsGetProcessId(requestor));
    event.OriginalAccess = (ULONG)originalAccess;
    event.FinalDesiredAccess = (ULONG)(*desiredAccess);
    event.ObjectKind = objectKind;
    event.Flags = eventFlags;
    AimsRecordEvent(&event);
    return OB_PREOP_SUCCESS;
}

static NTSTATUS AimsRegisterObjectCallbacks(VOID)
{
    OB_OPERATION_REGISTRATION operations[2];
    OB_CALLBACK_REGISTRATION registration;
    UNICODE_STRING altitude;

    RtlZeroMemory(operations, sizeof(operations));
    RtlZeroMemory(&registration, sizeof(registration));
    RtlInitUnicodeString(&altitude, AIMS_OB_ALTITUDE);

    operations[0].ObjectType = PsProcessType;
    operations[0].Operations = OB_OPERATION_HANDLE_CREATE | OB_OPERATION_HANDLE_DUPLICATE;
    operations[0].PreOperation = AimsObPreOperation;
    operations[0].PostOperation = NULL;
    operations[1].ObjectType = PsThreadType;
    operations[1].Operations = OB_OPERATION_HANDLE_CREATE | OB_OPERATION_HANDLE_DUPLICATE;
    operations[1].PreOperation = AimsObPreOperation;
    operations[1].PostOperation = NULL;

    registration.Version = OB_FLT_REGISTRATION_VERSION;
    registration.OperationRegistrationCount = RTL_NUMBER_OF(operations);
    registration.Altitude = altitude;
    registration.RegistrationContext = NULL;
    registration.OperationRegistration = operations;
    return ObRegisterCallbacks(&registration, &g_ObRegistrationHandle);
}

static NTSTATUS AimsCompleteIrp(_Inout_ PIRP Irp, _In_ NTSTATUS Status, _In_ ULONG_PTR Information)
{
    Irp->IoStatus.Status = Status;
    Irp->IoStatus.Information = Information;
    IoCompleteRequest(Irp, IO_NO_INCREMENT);
    return Status;
}

static NTSTATUS AimsCreateClose(_In_ PDEVICE_OBJECT DeviceObject, _Inout_ PIRP Irp)
{
    UNREFERENCED_PARAMETER(DeviceObject);
    return AimsCompleteIrp(Irp, STATUS_SUCCESS, 0);
}

static NTSTATUS AimsDeviceControl(_In_ PDEVICE_OBJECT DeviceObject, _Inout_ PIRP Irp)
{
    PIO_STACK_LOCATION stack = IoGetCurrentIrpStackLocation(Irp);
    ULONG code = stack->Parameters.DeviceIoControl.IoControlCode;
    ULONG inLength = stack->Parameters.DeviceIoControl.InputBufferLength;
    ULONG outLength = stack->Parameters.DeviceIoControl.OutputBufferLength;
    PVOID buffer = Irp->AssociatedIrp.SystemBuffer;
    NTSTATUS status = STATUS_INVALID_DEVICE_REQUEST;
    ULONG_PTR information = 0;
    UNREFERENCED_PARAMETER(DeviceObject);

    if (buffer == NULL) return AimsCompleteIrp(Irp, STATUS_INVALID_PARAMETER, 0);

    switch (code) {
    case IOCTL_AIMS_QUERY_STATUS:
        if (outLength < sizeof(AIMS_DRIVER_STATUS)) {
            status = STATUS_BUFFER_TOO_SMALL;
        } else {
            AIMS_DRIVER_STATUS result;
            KIRQL oldIrql;
            RtlZeroMemory(&result, sizeof(result));
            result.Version = AIMS_DRIVER_VERSION;
            result.TargetPid = AimsGetTargetPid();
            result.TargetCreateTime = AimsGetTargetCreateTime();
            result.PolicyFlags = (ULONG)InterlockedCompareExchange(&g_PolicyFlags, 0, 0);
            result.ObCallbackStatus = (ULONG)g_ObCallbackStatus;
            result.Flags = (g_ProcessNotifyRegistered ? AIMS_STATUS_PROCESS_CALLBACK : 0UL) |
                           (g_ImageNotifyRegistered ? AIMS_STATUS_IMAGE_CALLBACK : 0UL) |
                           (g_ThreadNotifyRegistered ? AIMS_STATUS_THREAD_CALLBACK : 0UL) |
                           (g_ObRegistrationHandle != NULL ? AIMS_STATUS_OBJECT_CALLBACK : 0UL);
            result.DroppedEvents = (ULONG)InterlockedCompareExchange(&g_DroppedEvents, 0, 0);
            KeAcquireSpinLock(&g_EventLock, &oldIrql);
            result.PendingEvents = (ULONG)(g_WriteSequence - g_ReadSequence);
            result.LastSequence = g_WriteSequence;
            KeReleaseSpinLock(&g_EventLock, oldIrql);
            RtlCopyMemory(buffer, &result, sizeof(result));
            information = sizeof(result);
            status = STATUS_SUCCESS;
        }
        break;

    case IOCTL_AIMS_SET_TARGET_PID:
        if (inLength < sizeof(AIMS_SET_TARGET_PID)) {
            status = STATUS_BUFFER_TOO_SMALL;
        } else {
            PAIMS_SET_TARGET_PID request = (PAIMS_SET_TARGET_PID)buffer;
            status = AimsSetTargetPid(request->TargetPid, request->ExpectedCreateTime);
        }
        break;

    case IOCTL_AIMS_SET_POLICY:
        if (inLength < sizeof(AIMS_SET_POLICY)) {
            status = STATUS_BUFFER_TOO_SMALL;
        } else {
            PAIMS_SET_POLICY request = (PAIMS_SET_POLICY)buffer;
            PEPROCESS controller = IoGetRequestorProcess(Irp);
            status = AimsSetPolicy(request->Flags, controller);
        }
        break;

    case IOCTL_AIMS_GET_EVENTS:
        if (outLength < FIELD_OFFSET(AIMS_EVENT_BATCH, Events)) {
            status = STATUS_BUFFER_TOO_SMALL;
        } else {
            PAIMS_EVENT_BATCH batch = (PAIMS_EVENT_BATCH)buffer;
            ULONG maxEvents = (outLength - FIELD_OFFSET(AIMS_EVENT_BATCH, Events)) /
                              sizeof(AIMS_RUNTIME_EVENT);
            ULONG count = 0;
            KIRQL oldIrql;
            if (maxEvents > AIMS_MAX_BATCH_EVENTS) maxEvents = AIMS_MAX_BATCH_EVENTS;
            batch->Count = 0;
            KeAcquireSpinLock(&g_EventLock, &oldIrql);
            while (count < maxEvents && g_ReadSequence < g_WriteSequence) {
                ULONGLONG next = g_ReadSequence + 1;
                AIMS_RUNTIME_EVENT* source = &g_Events[(next - 1) % AIMS_EVENT_CAPACITY];
                if (source->Sequence != next) {
                    ++g_ReadSequence;
                    continue;
                }
                RtlCopyMemory(&batch->Events[count], source, sizeof(*source));
                g_ReadSequence = next;
                ++count;
            }
            KeReleaseSpinLock(&g_EventLock, oldIrql);
            batch->Count = count;
            information = FIELD_OFFSET(AIMS_EVENT_BATCH, Events) +
                          count * sizeof(AIMS_RUNTIME_EVENT);
            status = STATUS_SUCCESS;
        }
        break;

    default:
        status = STATUS_INVALID_DEVICE_REQUEST;
        break;
    }
    return AimsCompleteIrp(Irp, status, information);
}

static VOID AimsUnload(_In_ PDRIVER_OBJECT DriverObject)
{
    PEPROCESS target = NULL;
    PEPROCESS controller = NULL;

    if (g_ObRegistrationHandle != NULL) {
        ObUnRegisterCallbacks(g_ObRegistrationHandle);
        g_ObRegistrationHandle = NULL;
    }
    if (g_ImageNotifyRegistered) {
        PsRemoveLoadImageNotifyRoutine(AimsImageNotify);
        g_ImageNotifyRegistered = FALSE;
    }
    if (g_ThreadNotifyRegistered) {
        PsRemoveCreateThreadNotifyRoutine(AimsThreadNotify);
        g_ThreadNotifyRegistered = FALSE;
    }
    if (g_ProcessNotifyRegistered) {
        PsSetCreateProcessNotifyRoutineEx(AimsProcessNotify, TRUE);
        g_ProcessNotifyRegistered = FALSE;
    }

    AimsTargetLockExclusive();
    target = g_TargetProcess;
    controller = g_ControllerProcess;
    g_TargetProcess = NULL;
    g_ControllerProcess = NULL;
    g_TargetPid = 0;
    g_TargetCreateTime = 0;
    InterlockedExchange(&g_PolicyFlags, 0);
    AimsTargetUnlockExclusive();

    if (target != NULL) ObDereferenceObject(target);
    if (controller != NULL) ObDereferenceObject(controller);
    if (g_DosName.Buffer != NULL) IoDeleteSymbolicLink(&g_DosName);
    if (g_DeviceObject != NULL) {
        IoDeleteDevice(g_DeviceObject);
        g_DeviceObject = NULL;
    }
    UNREFERENCED_PARAMETER(DriverObject);
}

NTSTATUS DriverEntry(_In_ PDRIVER_OBJECT DriverObject, _In_ PUNICODE_STRING RegistryPath)
{
    NTSTATUS status;
    UNICODE_STRING deviceName = RTL_CONSTANT_STRING(AIMS_DEVICE_NAME);
    UNICODE_STRING sddl = RTL_CONSTANT_STRING(L"D:P(A;;GA;;;SY)(A;;GA;;;BA)");
    UNREFERENCED_PARAMETER(RegistryPath);

    KeInitializeSpinLock(&g_EventLock);
    ExInitializePushLock(&g_TargetLock);
    RtlZeroMemory(g_Events, sizeof(g_Events));
    RtlInitUnicodeString(&g_DosName, AIMS_DOS_NAME);
    InterlockedExchange(&g_PolicyFlags, 0);
    InterlockedExchange(&g_DroppedEvents, 0);

    status = IoCreateDeviceSecure(DriverObject, 0, &deviceName, FILE_DEVICE_UNKNOWN,
                                  FILE_DEVICE_SECURE_OPEN, TRUE, &sddl,
                                  &GUID_DEVCLASS_AIMS_ORBIT, &g_DeviceObject);
    if (!NT_SUCCESS(status)) return status;
    g_DeviceObject->Flags |= DO_BUFFERED_IO;

    status = IoCreateSymbolicLink(&g_DosName, &deviceName);
    if (!NT_SUCCESS(status)) {
        IoDeleteDevice(g_DeviceObject);
        g_DeviceObject = NULL;
        return status;
    }

    DriverObject->MajorFunction[IRP_MJ_CREATE] = AimsCreateClose;
    DriverObject->MajorFunction[IRP_MJ_CLEANUP] = AimsCreateClose;
    DriverObject->MajorFunction[IRP_MJ_CLOSE] = AimsCreateClose;
    DriverObject->MajorFunction[IRP_MJ_DEVICE_CONTROL] = AimsDeviceControl;
    DriverObject->DriverUnload = AimsUnload;

    status = PsSetCreateProcessNotifyRoutineEx(AimsProcessNotify, FALSE);
    if (!NT_SUCCESS(status)) { AimsUnload(DriverObject); return status; }
    g_ProcessNotifyRegistered = TRUE;

    status = PsSetCreateThreadNotifyRoutine(AimsThreadNotify);
    if (!NT_SUCCESS(status)) { AimsUnload(DriverObject); return status; }
    g_ThreadNotifyRegistered = TRUE;

    status = PsSetLoadImageNotifyRoutine(AimsImageNotify);
    if (!NT_SUCCESS(status)) { AimsUnload(DriverObject); return status; }
    g_ImageNotifyRegistered = TRUE;

    /* Object callbacks are an optional capability; failure does not disable telemetry. */
    g_ObCallbackStatus = AimsRegisterObjectCallbacks();
    if (!NT_SUCCESS(g_ObCallbackStatus)) g_ObRegistrationHandle = NULL;

    g_DeviceObject->Flags &= ~DO_DEVICE_INITIALIZING;
    return STATUS_SUCCESS;
}
