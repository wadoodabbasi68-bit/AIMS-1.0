/*
 * AIMS ORBIT Game Runtime Driver (WDM, x64)
 *
 * Runtime data plane: a pinned shared-memory request/response mailbox.
 * The device exposes only two bootstrap IOCTLs (register/unregister channel).
 * Game reads are batched through the shared buffer and signalled by events;
 * no per-read METHOD_BUFFERED IOCTL is issued.
 *
 * This driver is intentionally read-only with respect to the target process.
 * It observes GameAssembly.dll load, pins the exact process object, validates
 * PID + creation time + module base/size, and serves bounded read batches.
 */
#include <ntifs.h>
#include <wdmsec.h>
#define AIMS_RUNTIME_KERNEL_TYPES 1
#include "include/AimsOrbitRuntimeProtocol.h"

#pragma comment(lib, "Wdmsec.lib")

#define AIMS_RUNTIME_DEVICE_NAME L"\\Device\\AimsOrbitGameRuntime"
#define AIMS_RUNTIME_DOS_NAME    L"\\DosDevices\\AimsOrbitGameRuntime"
#define AIMS_RUNTIME_POOL_TAG    'rOmA'
#define AIMS_RUNTIME_MAX_MODULE  ((ULONGLONG)0x80000000ULL)
#define AIMS_RUNTIME_USER_MIN    ((ULONGLONG)0x10000ULL)

C_ASSERT(sizeof(AIMS_RUNTIME_REGISTER_CHANNEL) == 32);
C_ASSERT(sizeof(AIMS_RUNTIME_READ_RANGE) == 16);
C_ASSERT(sizeof(AIMS_RUNTIME_READ_RESULT) == 8);
C_ASSERT(sizeof(AIMS_RUNTIME_REQUEST) == 2096);
C_ASSERT(sizeof(AIMS_RUNTIME_RESPONSE) == 66616);
C_ASSERT(sizeof(AIMS_RUNTIME_SHARED_CHANNEL) == 68720);

static const GUID GUID_DEVCLASS_AIMS_RUNTIME =
{ 0x7b1e4c19, 0x7a31, 0x4f12, { 0xb1, 0x47, 0x38, 0x91, 0x52, 0x0e, 0x6a, 0x44 } };

static PDEVICE_OBJECT g_DeviceObject = NULL;
static UNICODE_STRING g_DosName;
static KSPIN_LOCK g_ContextLock;
static KSPIN_LOCK g_GameLock;
static PVOID g_ActiveContext = NULL;
static PEPROCESS g_RobRunProcess = NULL;       /* referenced robrun.exe process */
static PEPROCESS g_GameAssemblyProcess = NULL; /* referenced image-load candidate */
static ULONG g_GameAssemblyPid = 0;
static ULONGLONG g_GameAssemblyCreateTime = 0;
static ULONGLONG g_GameAssemblyBase = 0;
static ULONGLONG g_GameAssemblySize = 0;
static PEPROCESS g_TargetProcess = NULL;       /* separately referenced attached process */
static ULONG g_TargetPid = 0;
static ULONGLONG g_TargetCreateTime = 0;
static ULONGLONG g_TargetModuleBase = 0;
static ULONGLONG g_TargetModuleSize = 0;
static BOOLEAN g_ProcessNotifyRegistered = FALSE;
static BOOLEAN g_ImageNotifyRegistered = FALSE;

typedef struct _AIMS_RUNTIME_FILE_CONTEXT {
    IO_REMOVE_LOCK RemoveLock; /* keeps the per-file context alive across in-flight IOCTLs */
    FAST_MUTEX ChannelMutex; /* serializes register/unregister/cleanup resource transitions */
    PEPROCESS OwnerProcess;
    PMDL SharedMdl;
    PAIMS_RUNTIME_SHARED_CHANNEL Shared;
    PKEVENT RequestEvent;
    PKEVENT ResponseEvent;
    PETHREAD WorkerThread;
    KEVENT StopEvent;
    volatile LONG Stopping;
    volatile LONG Registered;
    ULONGLONG LastRequestSequence;
} AIMS_RUNTIME_FILE_CONTEXT, *PAIMS_RUNTIME_FILE_CONTEXT;

static NTSTATUS AimsCompleteIrp(_Inout_ PIRP Irp, _In_ NTSTATUS Status, _In_ ULONG_PTR Information)
{
    Irp->IoStatus.Status = Status;
    Irp->IoStatus.Information = Information;
    IoCompleteRequest(Irp, IO_NO_INCREMENT);
    return Status;
}

static BOOLEAN AimsIsRobRunName(_In_opt_ PCUNICODE_STRING FullName)
{
    static const WCHAR wantedBuffer[] = L"robrun.exe";
    UNICODE_STRING wanted;
    UNICODE_STRING base;
    USHORT chars;
    USHORT start;
    USHORT i;

    if (FullName == NULL || FullName->Buffer == NULL || FullName->Length < sizeof(WCHAR))
        return FALSE;

    RtlInitUnicodeString(&wanted, wantedBuffer);
    chars = FullName->Length / sizeof(WCHAR);
    start = 0;
    for (i = 0; i < chars; ++i) {
        if (FullName->Buffer[i] == L'\\' || FullName->Buffer[i] == L'/')
            start = (USHORT)(i + 1);
    }
    if (start >= chars) return FALSE;
    base.Buffer = FullName->Buffer + start;
    base.Length = (USHORT)((chars - start) * sizeof(WCHAR));
    base.MaximumLength = base.Length;
    return RtlEqualUnicodeString(&base, &wanted, TRUE);
}

static BOOLEAN AimsIsRobRunProcess(_In_ PEPROCESS Process)
{
    KIRQL oldIrql;
    BOOLEAN isRobRun;
    KeAcquireSpinLock(&g_GameLock, &oldIrql);
    isRobRun = (g_RobRunProcess == Process);
    KeReleaseSpinLock(&g_GameLock, oldIrql);
    return isRobRun;
}

static BOOLEAN AimsIsGameAssemblyName(_In_opt_ PCUNICODE_STRING FullName)
{
    static const WCHAR wantedBuffer[] = L"GameAssembly.dll";
    UNICODE_STRING wanted;
    UNICODE_STRING base;
    USHORT chars;
    USHORT start;
    USHORT i;

    if (FullName == NULL || FullName->Buffer == NULL || FullName->Length < sizeof(WCHAR))
        return FALSE;

    RtlInitUnicodeString(&wanted, wantedBuffer);
    chars = FullName->Length / sizeof(WCHAR);
    start = 0;
    for (i = 0; i < chars; ++i) {
        if (FullName->Buffer[i] == L'\\' || FullName->Buffer[i] == L'/')
            start = (USHORT)(i + 1);
    }
    if (start >= chars) return FALSE;
    base.Buffer = FullName->Buffer + start;
    base.Length = (USHORT)((chars - start) * sizeof(WCHAR));
    base.MaximumLength = base.Length;
    return RtlEqualUnicodeString(&base, &wanted, TRUE);
}

static VOID AimsSetGameAssemblyCandidate(
    _In_ PEPROCESS Process,
    _In_ ULONG Pid,
    _In_ ULONGLONG Base,
    _In_ ULONGLONG Size)
{
    KIRQL oldIrql;
    PEPROCESS oldProcess;
    ULONGLONG createTime;

    if (Process == NULL || Pid == 0 || Base < AIMS_RUNTIME_USER_MIN || Size == 0 ||
        Size > AIMS_RUNTIME_MAX_MODULE || Base > MAXULONGLONG - Size)
        return;

    createTime = (ULONGLONG)PsGetProcessCreateTimeQuadPart(Process);
    ObReferenceObject(Process);

    KeAcquireSpinLock(&g_GameLock, &oldIrql);
    /* Recheck under the same lock used by process-exit cleanup. */
    if (g_RobRunProcess != Process) {
        KeReleaseSpinLock(&g_GameLock, oldIrql);
        ObDereferenceObject(Process);
        return;
    }
    oldProcess = g_GameAssemblyProcess;
    g_GameAssemblyProcess = Process;
    g_GameAssemblyPid = Pid;
    g_GameAssemblyCreateTime = createTime;
    g_GameAssemblyBase = Base;
    g_GameAssemblySize = Size;
    KeReleaseSpinLock(&g_GameLock, oldIrql);

    if (oldProcess != NULL) ObDereferenceObject(oldProcess);
}

static VOID AimsClearProcessReferences(_In_ PEPROCESS Process)
{
    KIRQL oldIrql;
    PEPROCESS oldRobRun = NULL;
    PEPROCESS oldCandidate = NULL;
    PEPROCESS oldTarget = NULL;

    KeAcquireSpinLock(&g_GameLock, &oldIrql);
    if (g_RobRunProcess == Process) {
        oldRobRun = g_RobRunProcess;
        g_RobRunProcess = NULL;
    }
    if (g_GameAssemblyProcess == Process) {
        oldCandidate = g_GameAssemblyProcess;
        g_GameAssemblyProcess = NULL;
        g_GameAssemblyPid = 0;
        g_GameAssemblyCreateTime = 0;
        g_GameAssemblyBase = 0;
        g_GameAssemblySize = 0;
    }
    if (g_TargetProcess == Process) {
        oldTarget = g_TargetProcess;
        g_TargetProcess = NULL;
        g_TargetPid = 0;
        g_TargetCreateTime = 0;
        g_TargetModuleBase = 0;
        g_TargetModuleSize = 0;
    }
    KeReleaseSpinLock(&g_GameLock, oldIrql);

    if (oldRobRun != NULL) ObDereferenceObject(oldRobRun);
    if (oldCandidate != NULL) ObDereferenceObject(oldCandidate);
    if (oldTarget != NULL) ObDereferenceObject(oldTarget);
}

static VOID AimsProcessNotify(
    _Inout_ PEPROCESS Process,
    _In_ HANDLE ProcessId,
    _Inout_opt_ PPS_CREATE_NOTIFY_INFO CreateInfo)
{
    if (CreateInfo == NULL) {
        AimsClearProcessReferences(Process);
        return;
    }

    /* Select the newest robrun.exe and invalidate every reference to the old
       process before accepting a GameAssembly image-load event for the new one. */
    if (AimsIsRobRunName(CreateInfo->ImageFileName)) {
        KIRQL oldIrql;
        PEPROCESS oldRobRun = NULL;
        PEPROCESS oldCandidate = NULL;
        PEPROCESS oldTarget = NULL;

        ObReferenceObject(Process);
        KeAcquireSpinLock(&g_GameLock, &oldIrql);
        oldRobRun = g_RobRunProcess;
        oldCandidate = g_GameAssemblyProcess;
        oldTarget = g_TargetProcess;

        g_RobRunProcess = Process;
        g_GameAssemblyProcess = NULL;
        g_GameAssemblyPid = 0;
        g_GameAssemblyCreateTime = 0;
        g_GameAssemblyBase = 0;
        g_GameAssemblySize = 0;
        g_TargetProcess = NULL;
        g_TargetPid = 0;
        g_TargetCreateTime = 0;
        g_TargetModuleBase = 0;
        g_TargetModuleSize = 0;
        KeReleaseSpinLock(&g_GameLock, oldIrql);

        /* Each slot owns its own object reference, even when pointers match. */
        if (oldRobRun != NULL) ObDereferenceObject(oldRobRun);
        if (oldCandidate != NULL) ObDereferenceObject(oldCandidate);
        if (oldTarget != NULL) ObDereferenceObject(oldTarget);
    }
    UNREFERENCED_PARAMETER(ProcessId);
}

static VOID AimsImageNotify(
    _In_opt_ PUNICODE_STRING FullImageName,
    _In_ HANDLE ProcessId,
    _In_ PIMAGE_INFO ImageInfo)
{
    PEPROCESS process = NULL;
    ULONG pid = HandleToULong(ProcessId);

    if (pid == 0 || ImageInfo == NULL || ImageInfo->SystemModeImage ||
        !AimsIsGameAssemblyName(FullImageName))
        return;

    if (NT_SUCCESS(PsLookupProcessByProcessId(ProcessId, &process))) {
        if (AimsIsRobRunProcess(process)) {
            AimsSetGameAssemblyCandidate(process, pid,
                (ULONGLONG)(ULONG_PTR)ImageInfo->ImageBase,
                (ULONGLONG)ImageInfo->ImageSize);
        }
        ObDereferenceObject(process);
    }
}

static VOID AimsReadCandidateSnapshot(
    _Out_ PULONG Pid,
    _Out_ PULONGLONG CreateTime,
    _Out_ PULONGLONG ModuleBase,
    _Out_ PULONGLONG ModuleSize)
{
    KIRQL oldIrql;
    KeAcquireSpinLock(&g_GameLock, &oldIrql);
    *Pid = g_GameAssemblyPid;
    *CreateTime = g_GameAssemblyCreateTime;
    *ModuleBase = g_GameAssemblyBase;
    *ModuleSize = g_GameAssemblySize;
    KeReleaseSpinLock(&g_GameLock, oldIrql);
}

static PEPROCESS AimsReferenceTarget(
    _Out_opt_ PULONG Pid,
    _Out_opt_ PULONGLONG CreateTime,
    _Out_opt_ PULONGLONG ModuleBase,
    _Out_opt_ PULONGLONG ModuleSize)
{
    KIRQL oldIrql;
    PEPROCESS process;

    KeAcquireSpinLock(&g_GameLock, &oldIrql);
    process = g_TargetProcess;
    if (process != NULL) ObReferenceObject(process);
    if (Pid) *Pid = g_TargetPid;
    if (CreateTime) *CreateTime = g_TargetCreateTime;
    if (ModuleBase) *ModuleBase = g_TargetModuleBase;
    if (ModuleSize) *ModuleSize = g_TargetModuleSize;
    KeReleaseSpinLock(&g_GameLock, oldIrql);
    return process;
}

static NTSTATUS AimsAttachGame(_In_ const AIMS_RUNTIME_REQUEST* Request)
{
    KIRQL oldIrql;
    PEPROCESS candidate = NULL;
    PEPROCESS lookup = NULL;
    PEPROCESS oldTarget = NULL;
    NTSTATUS status;
    ULONG pid;
    ULONGLONG createTime, base, size;

    if (Request->ProcessId == 0 || Request->CreationTime == 0 ||
        Request->ModuleBase < AIMS_RUNTIME_USER_MIN || Request->ModuleSize == 0 ||
        Request->ModuleSize > AIMS_RUNTIME_MAX_MODULE ||
        Request->ModuleBase > MAXULONGLONG - Request->ModuleSize)
        return STATUS_INVALID_PARAMETER;

    KeAcquireSpinLock(&g_GameLock, &oldIrql);
    candidate = g_GameAssemblyProcess;
    if (candidate != NULL) ObReferenceObject(candidate);
    pid = g_GameAssemblyPid;
    createTime = g_GameAssemblyCreateTime;
    base = g_GameAssemblyBase;
    size = g_GameAssemblySize;
    KeReleaseSpinLock(&g_GameLock, oldIrql);

    if (candidate == NULL) return STATUS_DEVICE_NOT_READY;
    if (pid != Request->ProcessId || createTime != Request->CreationTime ||
        base != Request->ModuleBase || size != Request->ModuleSize) {
        ObDereferenceObject(candidate);
        return STATUS_REVISION_MISMATCH;
    }

    status = PsLookupProcessByProcessId(ULongToHandle(Request->ProcessId), &lookup);
    if (!NT_SUCCESS(status)) {
        ObDereferenceObject(candidate);
        return status;
    }
    if (lookup != candidate ||
        (ULONGLONG)PsGetProcessCreateTimeQuadPart(lookup) != Request->CreationTime) {
        ObDereferenceObject(lookup);
        ObDereferenceObject(candidate);
        return STATUS_REVISION_MISMATCH;
    }
    ObDereferenceObject(lookup);

    KeAcquireSpinLock(&g_GameLock, &oldIrql);
    if (g_GameAssemblyProcess != candidate || g_GameAssemblyBase != base ||
        g_GameAssemblySize != size || g_GameAssemblyCreateTime != createTime) {
        KeReleaseSpinLock(&g_GameLock, oldIrql);
        ObDereferenceObject(candidate);
        return STATUS_RETRY;
    }
    oldTarget = g_TargetProcess;
    g_TargetProcess = candidate; /* transfer the reference taken above */
    g_TargetPid = pid;
    g_TargetCreateTime = createTime;
    g_TargetModuleBase = base;
    g_TargetModuleSize = size;
    KeReleaseSpinLock(&g_GameLock, oldIrql);

    if (oldTarget != NULL) ObDereferenceObject(oldTarget);
    return STATUS_SUCCESS;
}

static NTSTATUS AimsReadBatch(
    _In_ const AIMS_RUNTIME_REQUEST* Request,
    _Inout_ PAIMS_RUNTIME_SHARED_CHANNEL Shared)
{
    PEPROCESS target;
    KAPC_STATE apcState;
    ULONG index;
    ULONG total = 0;
    ULONG pid = 0;
    ULONGLONG createTime = 0, moduleBase = 0, moduleSize = 0;
    NTSTATUS overall = STATUS_SUCCESS;

    if (Request == NULL || Request->Count == 0 || Request->Count > AIMS_RUNTIME_MAX_READS)
        return STATUS_INVALID_PARAMETER;

    /* Use the kernel-owned request snapshot; never re-read mutable user pages here. */
    for (index = 0; index < Request->Count; ++index) {
        const AIMS_RUNTIME_READ_RANGE* range = &Request->Ranges[index];
        if (range->Length == 0 || range->Length > AIMS_RUNTIME_MAX_READ_BYTES ||
            range->Address < AIMS_RUNTIME_USER_MIN ||
            range->Address > MAXULONGLONG - range->Length ||
            range->DataOffset > AIMS_RUNTIME_DATA_CAPACITY ||
            range->Length > AIMS_RUNTIME_DATA_CAPACITY - range->DataOffset ||
            total > AIMS_RUNTIME_MAX_BATCH_BYTES - range->Length)
            return STATUS_INVALID_PARAMETER;
        total += range->Length;
    }

    target = AimsReferenceTarget(&pid, &createTime, &moduleBase, &moduleSize);
    if (target == NULL) return STATUS_DEVICE_NOT_READY;

    Shared->Response.Count = Request->Count;
    Shared->Response.TotalBytes = 0;
    Shared->Response.ProcessId = pid;
    Shared->Response.CreationTime = createTime;
    Shared->Response.ModuleBase = moduleBase;
    Shared->Response.ModuleSize = moduleSize;

    KeStackAttachProcess((PRKPROCESS)target, &apcState);
    for (index = 0; index < Request->Count; ++index) {
        const AIMS_RUNTIME_READ_RANGE* range = &Request->Ranges[index];
        AIMS_RUNTIME_READ_RESULT* result = &Shared->Response.Results[index];
        MM_COPY_ADDRESS source;
        SIZE_T copied = 0;
        ULONGLONG endAddress = range->Address + range->Length - 1;

        RtlZeroMemory(result, sizeof(*result));
        if (endAddress > (ULONGLONG)(ULONG_PTR)MmHighestUserAddress) {
            result->Status = STATUS_ACCESS_VIOLATION;
            if (NT_SUCCESS(overall)) overall = STATUS_PARTIAL_COPY;
            continue;
        }

        source.VirtualAddress = (PVOID)(ULONG_PTR)range->Address;
        result->Status = (LONG)MmCopyMemory(
            &Shared->Response.Data[range->DataOffset], source, range->Length,
            MM_COPY_MEMORY_VIRTUAL, &copied);
        result->BytesRead = (ULONG)copied;
        Shared->Response.TotalBytes += (ULONG)copied;
        if (!NT_SUCCESS((NTSTATUS)result->Status) || copied != range->Length) {
            if (NT_SUCCESS(overall)) overall = STATUS_PARTIAL_COPY;
        }
    }
    KeUnstackDetachProcess(&apcState);
    ObDereferenceObject(target);
    return overall;
}

static VOID AimsProcessSharedRequest(_Inout_ PAIMS_RUNTIME_FILE_CONTEXT Context)
{
    PAIMS_RUNTIME_SHARED_CHANNEL shared = Context->Shared;
    AIMS_RUNTIME_REQUEST requestSnapshot;
    ULONGLONG sequence;
    NTSTATUS status = STATUS_INVALID_DEVICE_REQUEST;
    ULONG pid = 0;
    ULONGLONG createTime = 0, moduleBase = 0, moduleSize = 0;

    sequence = (ULONGLONG)InterlockedCompareExchange64(
        (volatile LONG64*)&shared->Request.Sequence, 0, 0);
    if (sequence == 0 || sequence <= Context->LastRequestSequence)
        return;

    /*
     * The shared request resides in writable user memory. Snapshot it once into
     * nonpaged kernel stack storage before validating or using any range. This
     * prevents user-mode changes between validation and MmCopyMemory from
     * changing an address, length, or response offset after it was checked.
     */
    KeMemoryBarrier();
    RtlCopyMemory(&requestSnapshot, &shared->Request, sizeof(requestSnapshot));
    KeMemoryBarrier();

    RtlZeroMemory(shared->Response.Results, sizeof(shared->Response.Results));
    shared->Response.Count = 0;
    shared->Response.TotalBytes = 0;
    shared->Response.Flags = 0;

    if ((ULONGLONG)requestSnapshot.Sequence != sequence) {
        status = STATUS_RETRY;
    } else switch (requestSnapshot.Command) {
    case AIMS_RUNTIME_CMD_PING:
        status = STATUS_SUCCESS;
        break;

    case AIMS_RUNTIME_CMD_ATTACH_GAME:
        status = AimsAttachGame(&requestSnapshot);
        break;

    case AIMS_RUNTIME_CMD_DETACH_GAME: {
        KIRQL oldIrql;
        PEPROCESS oldTarget;
        KeAcquireSpinLock(&g_GameLock, &oldIrql);
        oldTarget = g_TargetProcess;
        g_TargetProcess = NULL;
        g_TargetPid = 0;
        g_TargetCreateTime = 0;
        g_TargetModuleBase = 0;
        g_TargetModuleSize = 0;
        KeReleaseSpinLock(&g_GameLock, oldIrql);
        if (oldTarget != NULL) ObDereferenceObject(oldTarget);
        status = STATUS_SUCCESS;
        break;
    }

    case AIMS_RUNTIME_CMD_QUERY_STATUS:
        status = STATUS_SUCCESS;
        break;

    case AIMS_RUNTIME_CMD_READ_BATCH:
        status = AimsReadBatch(&requestSnapshot, shared);
        break;

    default:
        status = STATUS_INVALID_DEVICE_REQUEST;
        break;
    }

    shared->Response.Status = (LONG)status;
    {
        PEPROCESS temporary = AimsReferenceTarget(&pid, &createTime, &moduleBase, &moduleSize);
        if (temporary != NULL) {
            shared->Response.Flags |= AIMS_RUNTIME_FLAG_TARGET_ATTACHED;
            ObDereferenceObject(temporary);
        } else {
            AimsReadCandidateSnapshot(&pid, &createTime, &moduleBase, &moduleSize);
            if (pid != 0) shared->Response.Flags |= AIMS_RUNTIME_FLAG_GAMEASSEMBLY_SEEN;
        }
    }
    shared->Response.ProcessId = pid;
    shared->Response.CreationTime = createTime;
    shared->Response.ModuleBase = moduleBase;
    shared->Response.ModuleSize = moduleSize;

    Context->LastRequestSequence = sequence;
    KeMemoryBarrier();
    InterlockedExchange64((volatile LONG64*)&shared->Response.CompletedSequence, (LONG64)sequence);
    KeSetEvent(Context->ResponseEvent, IO_NO_INCREMENT, FALSE);
}

static VOID AimsRuntimeWorker(_In_ PVOID StartContext)
{
    PAIMS_RUNTIME_FILE_CONTEXT context = (PAIMS_RUNTIME_FILE_CONTEXT)StartContext;
    PVOID waitObjects[2];
    waitObjects[0] = context->RequestEvent;
    waitObjects[1] = &context->StopEvent;

    for (;;) {
        NTSTATUS waitStatus = KeWaitForMultipleObjects(
            2, waitObjects, WaitAny, Executive, KernelMode, FALSE, NULL, NULL);
        if (waitStatus == STATUS_WAIT_1 || InterlockedCompareExchange(&context->Stopping, 0, 0) != 0)
            break;
        if (waitStatus == STATUS_WAIT_0 && context->Shared != NULL)
            AimsProcessSharedRequest(context);
    }
    PsTerminateSystemThread(STATUS_SUCCESS);
}

static VOID AimsFreeChannel(_Inout_ PAIMS_RUNTIME_FILE_CONTEXT Context)
{
    if (Context->WorkerThread != NULL) {
        InterlockedExchange(&Context->Stopping, 1);
        KeSetEvent(&Context->StopEvent, IO_NO_INCREMENT, FALSE);
        (VOID)KeWaitForSingleObject(Context->WorkerThread, Executive, KernelMode, FALSE, NULL);
        ObDereferenceObject(Context->WorkerThread);
        Context->WorkerThread = NULL;
    }
    if (Context->RequestEvent != NULL) {
        ObDereferenceObject(Context->RequestEvent);
        Context->RequestEvent = NULL;
    }
    if (Context->ResponseEvent != NULL) {
        ObDereferenceObject(Context->ResponseEvent);
        Context->ResponseEvent = NULL;
    }
    if (Context->SharedMdl != NULL) {
        if (Context->Shared != NULL) MmUnmapLockedPages(Context->Shared, Context->SharedMdl);
        MmUnlockPages(Context->SharedMdl);
        IoFreeMdl(Context->SharedMdl);
        Context->SharedMdl = NULL;
        Context->Shared = NULL;
    }
    InterlockedExchange(&Context->Registered, 0);
}

static NTSTATUS AimsRegisterChannel(
    _Inout_ PAIMS_RUNTIME_FILE_CONTEXT Context,
    _In_ const AIMS_RUNTIME_REGISTER_CHANNEL* Registration)
{
    PMDL mdl = NULL;
    PVOID mapped = NULL;
    PKEVENT requestEvent = NULL;
    PKEVENT responseEvent = NULL;
    NTSTATUS status;
    PVOID userBuffer = (PVOID)(ULONG_PTR)Registration->UserBuffer;
    HANDLE requestHandle = (HANDLE)(ULONG_PTR)Registration->RequestEventHandle;
    HANDLE responseHandle = (HANDLE)(ULONG_PTR)Registration->ResponseEventHandle;

    if (Context->OwnerProcess != PsGetCurrentProcess()) return STATUS_ACCESS_DENIED;
    if (InterlockedCompareExchange(&Context->Registered, 0, 0) != 0)
        return STATUS_DEVICE_BUSY;
    if (userBuffer == NULL || Registration->BufferSize != sizeof(AIMS_RUNTIME_SHARED_CHANNEL) ||
        (ULONG_PTR)userBuffer < (ULONG_PTR)0x10000 ||
        (ULONG_PTR)userBuffer > (ULONG_PTR)MmUserProbeAddress - Registration->BufferSize)
        return STATUS_INVALID_PARAMETER;

    status = ObReferenceObjectByHandle(requestHandle, SYNCHRONIZE, *ExEventObjectType,
        UserMode, (PVOID*)&requestEvent, NULL);
    if (!NT_SUCCESS(status)) return status;
    status = ObReferenceObjectByHandle(responseHandle, EVENT_MODIFY_STATE, *ExEventObjectType,
        UserMode, (PVOID*)&responseEvent, NULL);
    if (!NT_SUCCESS(status)) {
        ObDereferenceObject(requestEvent);
        return status;
    }
    if (requestEvent == responseEvent) {
        ObDereferenceObject(requestEvent);
        ObDereferenceObject(responseEvent);
        return STATUS_INVALID_PARAMETER;
    }

    mdl = IoAllocateMdl(userBuffer, Registration->BufferSize, FALSE, FALSE, NULL);
    if (mdl == NULL) {
        status = STATUS_INSUFFICIENT_RESOURCES;
        goto Failure;
    }
    __try {
        MmProbeAndLockPages(mdl, UserMode, IoModifyAccess);
    }
    __except (EXCEPTION_EXECUTE_HANDLER) {
        status = GetExceptionCode();
        IoFreeMdl(mdl);
        mdl = NULL;
        goto Failure;
    }

    mapped = MmGetSystemAddressForMdlSafe(mdl, NormalPagePriority | MdlMappingNoExecute);
    if (mapped == NULL) {
        status = STATUS_INSUFFICIENT_RESOURCES;
        MmUnlockPages(mdl);
        IoFreeMdl(mdl);
        mdl = NULL;
        goto Failure;
    }

    Context->SharedMdl = mdl;
    Context->Shared = (PAIMS_RUNTIME_SHARED_CHANNEL)mapped;
    Context->RequestEvent = requestEvent;
    Context->ResponseEvent = responseEvent;
    Context->LastRequestSequence = 0;
    KeInitializeEvent(&Context->StopEvent, NotificationEvent, FALSE);
    InterlockedExchange(&Context->Stopping, 0);

    RtlZeroMemory(Context->Shared, sizeof(*Context->Shared));
    Context->Shared->Magic = AIMS_RUNTIME_CHANNEL_MAGIC;
    Context->Shared->Version = AIMS_RUNTIME_CHANNEL_VERSION;
    KeMemoryBarrier();

    {
        HANDLE threadHandle = NULL;
        status = PsCreateSystemThread(&threadHandle, THREAD_ALL_ACCESS, NULL, NULL, NULL,
            AimsRuntimeWorker, Context);
        if (!NT_SUCCESS(status)) {
            AimsFreeChannel(Context);
            return status;
        }
        status = ObReferenceObjectByHandle(threadHandle, SYNCHRONIZE, *PsThreadType,
            KernelMode, (PVOID*)&Context->WorkerThread, NULL);
        if (!NT_SUCCESS(status)) {
            InterlockedExchange(&Context->Stopping, 1);
            KeSetEvent(&Context->StopEvent, IO_NO_INCREMENT, FALSE);
            (VOID)ZwWaitForSingleObject(threadHandle, FALSE, NULL);
            ZwClose(threadHandle);
            AimsFreeChannel(Context);
            return status;
        }
        ZwClose(threadHandle);
    }

    InterlockedExchange(&Context->Registered, 1);
    return STATUS_SUCCESS;

Failure:
    if (requestEvent != NULL) ObDereferenceObject(requestEvent);
    if (responseEvent != NULL) ObDereferenceObject(responseEvent);
    return status;
}

static NTSTATUS AimsCreateClose(_In_ PDEVICE_OBJECT DeviceObject, _Inout_ PIRP Irp)
{
    PIO_STACK_LOCATION stack = IoGetCurrentIrpStackLocation(Irp);
    PAIMS_RUNTIME_FILE_CONTEXT context;
    KIRQL oldIrql;
    UNREFERENCED_PARAMETER(DeviceObject);

    if (stack->MajorFunction == IRP_MJ_CREATE) {
        context = (PAIMS_RUNTIME_FILE_CONTEXT)ExAllocatePool2(
            POOL_FLAG_NON_PAGED, sizeof(*context), AIMS_RUNTIME_POOL_TAG);
        if (context == NULL) return AimsCompleteIrp(Irp, STATUS_INSUFFICIENT_RESOURCES, 0);
        RtlZeroMemory(context, sizeof(*context));
        IoInitializeRemoveLock(&context->RemoveLock, AIMS_RUNTIME_POOL_TAG, 0, 0);
        ExInitializeFastMutex(&context->ChannelMutex);
        context->OwnerProcess = PsGetCurrentProcess();
        ObReferenceObject(context->OwnerProcess);

        KeAcquireSpinLock(&g_ContextLock, &oldIrql);
        if (g_ActiveContext != NULL) {
            KeReleaseSpinLock(&g_ContextLock, oldIrql);
            ObDereferenceObject(context->OwnerProcess);
            ExFreePoolWithTag(context, AIMS_RUNTIME_POOL_TAG);
            return AimsCompleteIrp(Irp, STATUS_DEVICE_BUSY, 0);
        }
        g_ActiveContext = context;
        KeReleaseSpinLock(&g_ContextLock, oldIrql);
        stack->FileObject->FsContext = context;
        return AimsCompleteIrp(Irp, STATUS_SUCCESS, 0);
    }

    context = (PAIMS_RUNTIME_FILE_CONTEXT)stack->FileObject->FsContext;
    if (stack->MajorFunction == IRP_MJ_CLEANUP && context != NULL) {
        PEPROCESS oldTarget = NULL;
        KIRQL targetIrql;

        /* Take a cleanup reference, then wait for IOCTLs already using FsContext. */
        if (!NT_SUCCESS(IoAcquireRemoveLock(&context->RemoveLock, Irp)))
            return AimsCompleteIrp(Irp, STATUS_DELETE_PENDING, 0);
        IoReleaseRemoveLockAndWait(&context->RemoveLock, Irp);
        ExAcquireFastMutex(&context->ChannelMutex);
        AimsFreeChannel(context);
        KeAcquireSpinLock(&g_GameLock, &targetIrql);
        oldTarget = g_TargetProcess;
        g_TargetProcess = NULL;
        g_TargetPid = 0;
        g_TargetCreateTime = 0;
        g_TargetModuleBase = 0;
        g_TargetModuleSize = 0;
        KeReleaseSpinLock(&g_GameLock, targetIrql);
        if (oldTarget != NULL) ObDereferenceObject(oldTarget);

        KeAcquireSpinLock(&g_ContextLock, &oldIrql);
        if (g_ActiveContext == context) g_ActiveContext = NULL;
        KeReleaseSpinLock(&g_ContextLock, oldIrql);
        stack->FileObject->FsContext = NULL;
        if (context->OwnerProcess != NULL) ObDereferenceObject(context->OwnerProcess);
        ExReleaseFastMutex(&context->ChannelMutex);
        ExFreePoolWithTag(context, AIMS_RUNTIME_POOL_TAG);
    }
    return AimsCompleteIrp(Irp, STATUS_SUCCESS, 0);
}

static NTSTATUS AimsDeviceControl(_In_ PDEVICE_OBJECT DeviceObject, _Inout_ PIRP Irp)
{
    PIO_STACK_LOCATION stack = IoGetCurrentIrpStackLocation(Irp);
    PAIMS_RUNTIME_FILE_CONTEXT context =
        (PAIMS_RUNTIME_FILE_CONTEXT)stack->FileObject->FsContext;
    ULONG code = stack->Parameters.DeviceIoControl.IoControlCode;
    ULONG inLength = stack->Parameters.DeviceIoControl.InputBufferLength;
    PVOID input = Irp->AssociatedIrp.SystemBuffer;
    NTSTATUS status = STATUS_INVALID_DEVICE_REQUEST;
    UNREFERENCED_PARAMETER(DeviceObject);

    if (context == NULL)
        return AimsCompleteIrp(Irp, STATUS_ACCESS_DENIED, 0);

    status = IoAcquireRemoveLock(&context->RemoveLock, Irp);
    if (!NT_SUCCESS(status))
        return AimsCompleteIrp(Irp, status, 0);

    if (context->OwnerProcess != PsGetCurrentProcess()) {
        IoReleaseRemoveLock(&context->RemoveLock, Irp);
        return AimsCompleteIrp(Irp, STATUS_ACCESS_DENIED, 0);
    }

    if (code == IOCTL_AIMS_RUNTIME_REGISTER_CHANNEL || code == IOCTL_AIMS_RUNTIME_UNREGISTER_CHANNEL) {
        ExAcquireFastMutex(&context->ChannelMutex);
        if (code == IOCTL_AIMS_RUNTIME_REGISTER_CHANNEL) {
            if (input == NULL || inLength < sizeof(AIMS_RUNTIME_REGISTER_CHANNEL))
                status = STATUS_BUFFER_TOO_SMALL;
            else
                status = AimsRegisterChannel(context, (const AIMS_RUNTIME_REGISTER_CHANNEL*)input);
        } else {
            AimsFreeChannel(context);
            status = STATUS_SUCCESS;
        }
        ExReleaseFastMutex(&context->ChannelMutex);
    }
    IoReleaseRemoveLock(&context->RemoveLock, Irp);
    return AimsCompleteIrp(Irp, status, 0);
}

static NTSTATUS AimsUnsupported(_In_ PDEVICE_OBJECT DeviceObject, _Inout_ PIRP Irp)
{
    UNREFERENCED_PARAMETER(DeviceObject);
    return AimsCompleteIrp(Irp, STATUS_INVALID_DEVICE_REQUEST, 0);
}

static VOID AimsDriverUnload(_In_ PDRIVER_OBJECT DriverObject)
{
    PEPROCESS robrun = NULL;
    PEPROCESS candidate = NULL;
    PEPROCESS target = NULL;
    PAIMS_RUNTIME_FILE_CONTEXT activeContext = NULL;
    KIRQL oldIrql;
    ULONG index;

    /* Stop callbacks before releasing any object they may reference. */
    if (g_ImageNotifyRegistered) {
        PsRemoveLoadImageNotifyRoutine(AimsImageNotify);
        g_ImageNotifyRegistered = FALSE;
    }
    if (g_ProcessNotifyRegistered) {
        PsSetCreateProcessNotifyRoutineEx(AimsProcessNotify, TRUE);
        g_ProcessNotifyRegistered = FALSE;
    }

    /* A manual unload path must not strand the pinned MDL or worker thread. */
    KeAcquireSpinLock(&g_ContextLock, &oldIrql);
    activeContext = (PAIMS_RUNTIME_FILE_CONTEXT)g_ActiveContext;
    g_ActiveContext = NULL;
    KeReleaseSpinLock(&g_ContextLock, oldIrql);
    if (activeContext != NULL) {
        if (NT_SUCCESS(IoAcquireRemoveLock(&activeContext->RemoveLock, NULL)))
            IoReleaseRemoveLockAndWait(&activeContext->RemoveLock, NULL);
        ExAcquireFastMutex(&activeContext->ChannelMutex);
        AimsFreeChannel(activeContext);
        if (activeContext->OwnerProcess != NULL)
            ObDereferenceObject(activeContext->OwnerProcess);
        ExReleaseFastMutex(&activeContext->ChannelMutex);
        ExFreePoolWithTag(activeContext, AIMS_RUNTIME_POOL_TAG);
    }

    KeAcquireSpinLock(&g_GameLock, &oldIrql);
    robrun = g_RobRunProcess;
    candidate = g_GameAssemblyProcess;
    target = g_TargetProcess;
    g_RobRunProcess = NULL;
    g_GameAssemblyProcess = NULL;
    g_TargetProcess = NULL;
    g_GameAssemblyPid = g_TargetPid = 0;
    g_GameAssemblyCreateTime = g_TargetCreateTime = 0;
    g_GameAssemblyBase = g_TargetModuleBase = 0;
    g_GameAssemblySize = g_TargetModuleSize = 0;
    KeReleaseSpinLock(&g_GameLock, oldIrql);

    if (robrun != NULL) ObDereferenceObject(robrun);
    if (candidate != NULL) ObDereferenceObject(candidate);
    if (target != NULL) ObDereferenceObject(target);
    if (g_DosName.Buffer != NULL) IoDeleteSymbolicLink(&g_DosName);
    if (g_DeviceObject != NULL) IoDeleteDevice(g_DeviceObject);
    for (index = 0; index <= IRP_MJ_MAXIMUM_FUNCTION; ++index)
        DriverObject->MajorFunction[index] = AimsUnsupported;
}

NTSTATUS DriverEntry(_In_ PDRIVER_OBJECT DriverObject, _In_ PUNICODE_STRING RegistryPath)
{
    NTSTATUS status;
    UNICODE_STRING deviceName;
    UNICODE_STRING sddl;
    ULONG index;
    UNREFERENCED_PARAMETER(RegistryPath);

    KeInitializeSpinLock(&g_ContextLock);
    KeInitializeSpinLock(&g_GameLock);
    RtlInitUnicodeString(&deviceName, AIMS_RUNTIME_DEVICE_NAME);
    RtlInitUnicodeString(&g_DosName, AIMS_RUNTIME_DOS_NAME);
    RtlInitUnicodeString(&sddl, L"D:P(A;;GA;;;SY)(A;;GA;;;BA)");

    status = IoCreateDeviceSecure(DriverObject, 0, &deviceName, FILE_DEVICE_UNKNOWN,
        FILE_DEVICE_SECURE_OPEN, FALSE, &sddl, &GUID_DEVCLASS_AIMS_RUNTIME, &g_DeviceObject);
    if (!NT_SUCCESS(status)) return status;

    status = IoCreateSymbolicLink(&g_DosName, &deviceName);
    if (!NT_SUCCESS(status)) {
        IoDeleteDevice(g_DeviceObject);
        g_DeviceObject = NULL;
        return status;
    }

    for (index = 0; index <= IRP_MJ_MAXIMUM_FUNCTION; ++index)
        DriverObject->MajorFunction[index] = AimsUnsupported;
    DriverObject->MajorFunction[IRP_MJ_CREATE] = AimsCreateClose;
    DriverObject->MajorFunction[IRP_MJ_CLEANUP] = AimsCreateClose;
    DriverObject->MajorFunction[IRP_MJ_CLOSE] = AimsCreateClose;
    DriverObject->MajorFunction[IRP_MJ_DEVICE_CONTROL] = AimsDeviceControl;
    DriverObject->DriverUnload = AimsDriverUnload;

    status = PsSetCreateProcessNotifyRoutineEx(AimsProcessNotify, FALSE);
    if (!NT_SUCCESS(status)) goto Failure;
    g_ProcessNotifyRegistered = TRUE;

    status = PsSetLoadImageNotifyRoutine(AimsImageNotify);
    if (!NT_SUCCESS(status)) goto Failure;
    g_ImageNotifyRegistered = TRUE;

    g_DeviceObject->Flags |= DO_BUFFERED_IO;
    g_DeviceObject->Flags &= ~DO_DEVICE_INITIALIZING;
    return STATUS_SUCCESS;

Failure:
    if (g_ProcessNotifyRegistered) {
        PsSetCreateProcessNotifyRoutineEx(AimsProcessNotify, TRUE);
        g_ProcessNotifyRegistered = FALSE;
    }
    IoDeleteSymbolicLink(&g_DosName);
    IoDeleteDevice(g_DeviceObject);
    g_DeviceObject = NULL;
    return status;
}
