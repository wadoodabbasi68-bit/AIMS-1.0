/* na.c v8 — final. ZwCreateFile used for all file opens. */
#include <ntifs.h>
#include <ntimage.h>

#define NA_POOL_TAG        'xNaT'
#define NA_MAGIC           0x4E413356UL
#define NA_READY           0x4E415244UL
#define NA_FAIL            0x4E41464CUL
#define NA_MAX_XFER        0x4000
#define NA_BATCH_MAX       48
#define NA_MAX_MOD         128

#define NA_CMD_READ        0x11
#define NA_CMD_WRITE       0x22
#define NA_CMD_BASE        0x33
#define NA_CMD_MOD         0x44
#define NA_CMD_BATCH       0x55
#define NA_CMD_REGION      0x77
#define NA_CMD_ALLOC       0x88
#define NA_CMD_EXIT        0x99

#define EPROCESS_DTB       0x028

typedef struct _NA_ITEM {
    ULONGLONG addr;
    ULONG     off;
    ULONG     size;
} NA_ITEM;

typedef struct _NA_REGION {
    ULONGLONG base;
    ULONGLONG size;
    ULONG     state;
    ULONG     protect;
    ULONG     type;
    ULONG     pad;
} NA_REGION;

typedef struct _NA_CTX {
    volatile LONG  seq;
    volatile LONG  seq_out;
    volatile ULONG ready;
    ULONG          key;
    ULONG          cmd;
    ULONG          pid;
    ULONG          size;
    ULONG          count;
    ULONG          total;
    ULONG          protect;
    ULONGLONG      addr;
    NTSTATUS       status;
    NA_REGION      region;
    NA_ITEM        items[NA_BATCH_MAX];
    UCHAR          data[NA_MAX_XFER];
} NA_CTX, *PNA_CTX;

typedef struct _NA_HANDOFF {
    ULONG     Magic;
    ULONG     Key;
    ULONG     Pid;
    ULONG     StructSize;
    ULONGLONG UserVa;      /* driver fills in: user VA of the mapped mailbox */
    ULONG     State;       /* 0 = pending, NA_READY = mapped, NA_FAIL = rejected */
    ULONG     Status;      /* NTSTATUS when State == NA_FAIL */
} NA_HANDOFF, *PNA_HANDOFF;

static ULONG           g_key    = 0;
static PNA_CTX         g_ctx    = NULL;
static PMDL            g_mdl    = NULL;
static PVOID           g_userVa = NULL;
static volatile LONG   g_active = 0;
static volatile LONG   g_cr3Pid = 0;
static volatile LONG64 g_cr3    = 0;

typedef PVOID (NTAPI *PFN_GetPeb)(PEPROCESS);
static PFN_GetPeb NaGetPebFn = NULL;

static VOID NaHandshakeThread(PVOID);
static VOID NaWorker(PVOID);

extern IMAGE_DOS_HEADER __ImageBase;

/* kd2/kdmapper skips the header page by default, so the MZ scan below the
   allocation is dead. __ImageBase is relocated by the mapper to the adjusted
   image base (allocation - SizeOfHeaders), which is what RVA math needs. */
static PVOID NaOwnBase(VOID) {
    return (PVOID)&__ImageBase;
}

typedef struct _RT { ULONG B, E, U; } RT;
typedef BOOLEAN (NTAPI *PFN_AddFT)(PVOID, ULONG, ULONG64);

static BOOLEAN NaRegExc(PVOID base) {
    if (!base || (ULONG_PTR)base < 0x0000800000000000ULL) return FALSE;
    if (!MmIsAddressValid(base)) return FALSE;

    /* kd2 strips the header page by default: verify a real PE header before
       touching it, otherwise skip registration and keep the driver running */
    USHORT mz = 0;
    SIZE_T got = 0;
    MM_COPY_ADDRESS probe;
    probe.VirtualAddress = base;
    if (!NT_SUCCESS(MmCopyMemory(&mz, probe, sizeof(mz), MM_COPY_MEMORY_VIRTUAL, &got)) ||
        got != sizeof(mz) || mz != IMAGE_DOS_SIGNATURE)
        return FALSE;

    ULONG lfanew = *(ULONG*)((PUCHAR)base + 0x3C);
    if (lfanew < 0x40 || lfanew + 0xA8 > 0x1000) return FALSE;   /* NT hdr + exception dir */
    PUCHAR nt = (PUCHAR)base + lfanew;
    if (*(ULONG*)nt != 0x00004550UL) return FALSE;

    ULONG rva = *(ULONG*)(nt + 160);
    ULONG sz  = *(ULONG*)(nt + 164);
    if (!rva || !sz) return FALSE;
    UNICODE_STRING n;
    RtlInitUnicodeString(&n, L"RtlAddFunctionTable");
    PFN_AddFT fn = (PFN_AddFT)MmGetSystemRoutineAddress(&n);
    return fn ? fn((PUCHAR)base + rva, sz / sizeof(RT), (ULONG64)base) : FALSE;
}

static PVOID NaGetPeb(PEPROCESS p) {
    if (NaGetPebFn) {
        __try { return NaGetPebFn(p); } __except (EXCEPTION_EXECUTE_HANDLER) { }
    }
    return NULL;
}

#define PTE_PRES  0x1ULL
#define PTE_LARGE 0x80ULL
#define PFN_MASK  0x000FFFFFFFFFF000ULL

static ULONGLONG NaReadPhys64(ULONGLONG pa) {
    ULONGLONG val = 0;
    PHYSICAL_ADDRESS phys;
    phys.QuadPart = (LONGLONG)(pa & ~0x7ULL);
    MM_COPY_ADDRESS src;
    src.PhysicalAddress = phys;
    SIZE_T copied = 0;
    if (!NT_SUCCESS(MmCopyMemory(&val, src, 8, MM_COPY_MEMORY_PHYSICAL, &copied)) || copied != 8)
        return 0;
    return val;
}

static ULONGLONG NaTranslate(ULONGLONG cr3, ULONGLONG va) {
    ULONGLONG e;
    e = NaReadPhys64((cr3 & PFN_MASK) + ((va >> 39) & 0x1FF) * 8);
    if (!(e & PTE_PRES)) return 0;
    e = NaReadPhys64((e & PFN_MASK) + ((va >> 30) & 0x1FF) * 8);
    if (!(e & PTE_PRES)) return 0;
    if (e & PTE_LARGE) return (e & 0x000FFFFFC0000000ULL) + (va & 0x3FFFFFFF);
    e = NaReadPhys64((e & PFN_MASK) + ((va >> 21) & 0x1FF) * 8);
    if (!(e & PTE_PRES)) return 0;
    if (e & PTE_LARGE) return (e & 0x000FFFFFFFE00000ULL) + (va & 0x1FFFFF);
    e = NaReadPhys64((e & PFN_MASK) + ((va >> 12) & 0x1FF) * 8);
    if (!(e & PTE_PRES)) return 0;
    return (e & PFN_MASK) + (va & 0xFFF);
}

static NTSTATUS NaCr3Read(ULONGLONG cr3, ULONGLONG va, PVOID dst, ULONG sz) {
    PUCHAR d = (PUCHAR)dst;
    UCHAR tmp[0x1000];
    while (sz) {
        ULONGLONG pa = NaTranslate(cr3, va);
        if (!pa) return STATUS_ACCESS_VIOLATION;
        ULONG chunk = 0x1000 - (ULONG)(va & 0xFFF);
        if (chunk > sz) chunk = sz;
        PHYSICAL_ADDRESS phys;
        phys.QuadPart = (LONGLONG)(pa & ~0xFFFULL);
        MM_COPY_ADDRESS src;
        src.PhysicalAddress = phys;
        SIZE_T copied = 0;
        if (!NT_SUCCESS(MmCopyMemory(tmp, src, 0x1000, MM_COPY_MEMORY_PHYSICAL, &copied)) || copied != 0x1000)
            return STATUS_IO_DEVICE_ERROR;
        RtlCopyMemory(d, tmp + (pa & 0xFFF), chunk);
        va += chunk; d += chunk; sz -= chunk;
    }
    return STATUS_SUCCESS;
}

static ULONGLONG NaGetCr3(ULONG pid) {
    LONG cachedPid = InterlockedCompareExchange(&g_cr3Pid, 0, 0);
    if ((ULONG)cachedPid == pid) {
        ULONGLONG c = (ULONGLONG)InterlockedCompareExchange64(&g_cr3, 0, 0);
        if (c) return c;
    }
    PEPROCESS p;
    if (!NT_SUCCESS(PsLookupProcessByProcessId((HANDLE)(ULONG_PTR)pid, &p))) return 0;
    ULONGLONG cr3 = 0;
    __try { cr3 = *(ULONGLONG*)((PUCHAR)p + EPROCESS_DTB); }
    __except (EXCEPTION_EXECUTE_HANDLER) {}
    ObDereferenceObject(p);
    if (cr3) {
        InterlockedExchange64(&g_cr3, (LONG64)cr3);
        InterlockedExchange(&g_cr3Pid, (LONG)pid);
    }
    return cr3;
}

typedef NTSTATUS (*FN_CB)(PEPROCESS, PVOID);

static NTSTATUS NaWithAttach(ULONG pid, FN_CB cb, PVOID arg) {
    PEPROCESS p;
    NTSTATUS st = PsLookupProcessByProcessId((HANDLE)(ULONG_PTR)pid, &p);
    if (!NT_SUCCESS(st)) return st;
    KAPC_STATE apc;
    KeStackAttachProcess((PRKPROCESS)p, &apc);
    st = cb(p, arg);
    KeUnstackDetachProcess(&apc);
    ObDereferenceObject(p);
    return st;
}

typedef struct _READ_ARGS {
    PVOID     dst;
    ULONGLONG srcAddr;
    ULONG     sz;
} READ_ARGS;

static NTSTATUS NaCbReadFwd(PEPROCESS p, PVOID arg) {
    UNREFERENCED_PARAMETER(p);
    READ_ARGS* a = (READ_ARGS*)arg;
    NTSTATUS st = STATUS_UNSUCCESSFUL;
    __try {
        ProbeForRead((PVOID)(ULONG_PTR)a->srcAddr, a->sz, 1);
        RtlCopyMemory(a->dst, (PVOID)(ULONG_PTR)a->srcAddr, a->sz);
        st = STATUS_SUCCESS;
    } __except (EXCEPTION_EXECUTE_HANDLER) { st = GetExceptionCode(); }
    return st;
}

static NTSTATUS NaCbWrite(PEPROCESS p, PVOID arg) {
    UNREFERENCED_PARAMETER(p);
    PNA_CTX c = (PNA_CTX)arg;
    NTSTATUS st = STATUS_UNSUCCESSFUL;
    __try {
        ProbeForWrite((PVOID)(ULONG_PTR)c->addr, c->size, 1);
        RtlCopyMemory((PVOID)(ULONG_PTR)c->addr, c->data, c->size);
        st = STATUS_SUCCESS;
    } __except (EXCEPTION_EXECUTE_HANDLER) { st = GetExceptionCode(); }
    return st;
}

static NTSTATUS NaCbBase(PEPROCESS p, PVOID arg) {
    UNREFERENCED_PARAMETER(p);
    PNA_CTX c = (PNA_CTX)arg;
    NTSTATUS st = STATUS_UNSUCCESSFUL;
    __try {
        PVOID peb = NaGetPeb(p);
        if (peb) {
            *(ULONGLONG*)c->data = *(ULONGLONG*)((PUCHAR)peb + 0x10);
            st = STATUS_SUCCESS;
        }
    } __except (EXCEPTION_EXECUTE_HANDLER) { st = GetExceptionCode(); }
    return st;
}

static NTSTATUS NaCbMod(PEPROCESS p, PVOID arg) {
    UNREFERENCED_PARAMETER(p);
    PNA_CTX c = (PNA_CTX)arg;
    NTSTATUS st = STATUS_NOT_FOUND;
    __try {
        PVOID peb = NaGetPeb(p);
        if (!peb) return STATUS_INVALID_PARAMETER;
        PVOID ldr = *(PVOID*)((PUCHAR)peb + 0x18);
        if (!ldr) return STATUS_INVALID_PARAMETER;
        LIST_ENTRY* head = (LIST_ENTRY*)((PUCHAR)ldr + 0x10);
        LIST_ENTRY* cur = head->Flink;
        WCHAR* want = (WCHAR*)c->data;
        ULONG wl = 0;
        while (wl < NA_MAX_MOD && want[wl]) wl++;
        UNICODE_STRING w;
        w.Length = (USHORT)(wl * sizeof(WCHAR));
        w.MaximumLength = w.Length;
        w.Buffer = want;
        ULONG safety = 0;
        while (cur != head && safety++ < 1024) {
            PVOID base = *(PVOID*)((PUCHAR)cur + 0x30);
            UNICODE_STRING* name = (UNICODE_STRING*)((PUCHAR)cur + 0x58);
            if (name->Buffer && name->Length && RtlEqualUnicodeString(name, &w, TRUE)) {
                c->addr = (ULONGLONG)(ULONG_PTR)base;
                c->size = *(ULONG*)((PUCHAR)cur + 0x40);
                st = STATUS_SUCCESS;
                break;
            }
            cur = cur->Flink;
        }
    } __except (EXCEPTION_EXECUTE_HANDLER) { st = GetExceptionCode(); }
    return st;
}

static NTSTATUS NaCbRegion(PEPROCESS p, PVOID arg) {
    UNREFERENCED_PARAMETER(p);
    PNA_CTX c = (PNA_CTX)arg;
    NTSTATUS st = STATUS_UNSUCCESSFUL;
    __try {
        MEMORY_BASIC_INFORMATION mbi;
        SIZE_T ret;
        st = ZwQueryVirtualMemory(ZwCurrentProcess(), (PVOID)(ULONG_PTR)c->addr,
                                   MemoryBasicInformation, &mbi, sizeof(mbi), &ret);
        if (NT_SUCCESS(st)) {
            c->region.base    = (ULONGLONG)(ULONG_PTR)mbi.BaseAddress;
            c->region.size    = (ULONGLONG)mbi.RegionSize;
            c->region.state   = mbi.State;
            c->region.protect = mbi.Protect;
            c->region.type    = mbi.Type;
        }
    } __except (EXCEPTION_EXECUTE_HANDLER) { st = GetExceptionCode(); }
    return st;
}

static NTSTATUS NaCbAlloc(PEPROCESS p, PVOID arg) {
    UNREFERENCED_PARAMETER(p);
    PNA_CTX c = (PNA_CTX)arg;
    NTSTATUS st = STATUS_UNSUCCESSFUL;
    __try {
        PVOID base = NULL;
        SIZE_T size = c->size;
        st = ZwAllocateVirtualMemory(ZwCurrentProcess(), &base, 0, &size,
                                     MEM_COMMIT | MEM_RESERVE, c->protect);
        if (NT_SUCCESS(st))
            *(ULONGLONG*)c->data = (ULONGLONG)(ULONG_PTR)base;
    } __except (EXCEPTION_EXECUTE_HANDLER) { st = GetExceptionCode(); }
    return st;
}

static NTSTATUS NaCbBatch(PEPROCESS p, PVOID arg) {
    UNREFERENCED_PARAMETER(p);
    PNA_CTX c = (PNA_CTX)arg;
    if (!c->count || c->count > NA_BATCH_MAX || !c->total || c->total > NA_MAX_XFER)
        return STATUS_INVALID_PARAMETER;
    for (ULONG i = 0; i < c->count; i++) {
        NA_ITEM* it = &c->items[i];
        if (!it->size || (ULONGLONG)it->off + it->size > c->total)
            return STATUS_INVALID_PARAMETER;
    }
    for (ULONG i = 0; i < c->count; i++) {
        NA_ITEM* it = &c->items[i];
        __try {
            ProbeForRead((PVOID)(ULONG_PTR)it->addr, it->size, 1);
            RtlCopyMemory(c->data + it->off, (PVOID)(ULONG_PTR)it->addr, it->size);
        } __except (EXCEPTION_EXECUTE_HANDLER) {
            RtlZeroMemory(c->data + it->off, it->size);
        }
    }
    return STATUS_SUCCESS;
}

static NTSTATUS NaSafeRead(ULONG pid, ULONGLONG addr, PVOID dst, ULONG sz) {
    ULONGLONG cr3 = NaGetCr3(pid);
    if (cr3) {
        NTSTATUS st = NaCr3Read(cr3, addr, dst, sz);
        if (NT_SUCCESS(st)) return st;
    }
    READ_ARGS a;
    a.dst = dst;
    a.srcAddr = addr;
    a.sz = sz;
    return NaWithAttach(pid, NaCbReadFwd, &a);
}

static NTSTATUS NaProcReq(PNA_CTX c) {
    if (c->key != g_key) return STATUS_ACCESS_DENIED;
    switch (c->cmd) {
    case NA_CMD_READ:
        if (!c->size || c->size > NA_MAX_XFER) return STATUS_INVALID_PARAMETER;
        return NaSafeRead(c->pid, c->addr, c->data, c->size);
    case NA_CMD_WRITE:
        if (!c->size || c->size > NA_MAX_XFER) return STATUS_INVALID_PARAMETER;
        return NaWithAttach(c->pid, NaCbWrite, c);
    case NA_CMD_BASE:
        return NaWithAttach(c->pid, NaCbBase, c);
    case NA_CMD_MOD:
        return NaWithAttach(c->pid, NaCbMod, c);
    case NA_CMD_REGION:
        return NaWithAttach(c->pid, NaCbRegion, c);
    case NA_CMD_ALLOC:
        return NaWithAttach(c->pid, NaCbAlloc, c);
    case NA_CMD_BATCH:
        return NaWithAttach(c->pid, NaCbBatch, c);
    case NA_CMD_EXIT:
        InterlockedExchange(&g_active, 0);
        return STATUS_SUCCESS;
    default:
        return STATUS_INVALID_DEVICE_REQUEST;
    }
}

static VOID NaWorker(PVOID unused) {
    UNREFERENCED_PARAMETER(unused);
    PNA_CTX c = g_ctx;
    if (!c) { PsTerminateSystemThread(STATUS_SUCCESS); return; }
    LARGE_INTEGER delay;
    delay.QuadPart = -10000LL;
    LONG idleCount = 0;
    while (InterlockedCompareExchange(&g_active, 1, 1) == 1) {
        LONG cur = InterlockedCompareExchange(&c->seq, 0, 0);
        if (cur != InterlockedCompareExchange(&c->seq_out, 0, 0)) {
            c->status = NaProcReq(c);
            KeMemoryBarrier();
            InterlockedExchange(&c->seq_out, cur);
            idleCount = 0;
            delay.QuadPart = -10000LL;
        } else {
            idleCount++;
            delay.QuadPart = (idleCount > 10) ? -100000LL : -10000LL;
        }
        KeDelayExecutionThread(KernelMode, FALSE, &delay);
    }
    PsTerminateSystemThread(STATUS_SUCCESS);
}

/* ---- handoff I/O using ZwCreateFile (11-arg) ---- */
static const WCHAR kHandoffPath[] = L"\\SystemRoot\\Temp\\nvcache\\a.dat";

static NTSTATUS NaReadHandoffOnce(PNA_HANDOFF pOut) {
    UNICODE_STRING us;
    RtlInitUnicodeString(&us, kHandoffPath);
    OBJECT_ATTRIBUTES oa;
    InitializeObjectAttributes(&oa, &us, OBJ_CASE_INSENSITIVE | OBJ_KERNEL_HANDLE, NULL, NULL);
    HANDLE h = NULL;
    IO_STATUS_BLOCK iosb;
    NTSTATUS st = ZwCreateFile(&h, GENERIC_READ, &oa, &iosb, NULL, FILE_ATTRIBUTE_NORMAL,
                               FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, FILE_OPEN,
                               FILE_SYNCHRONOUS_IO_NONALERT | FILE_NON_DIRECTORY_FILE, NULL, 0);
    if (!NT_SUCCESS(st)) return st;
    FILE_STANDARD_INFORMATION fsi;
    st = ZwQueryInformationFile(h, &iosb, &fsi, sizeof(fsi), FileStandardInformation);
    if (!NT_SUCCESS(st) || fsi.EndOfFile.QuadPart != sizeof(NA_HANDOFF)) {
        ZwClose(h);
        return STATUS_INVALID_FILE_FOR_SECTION;
    }
    LARGE_INTEGER off;
    off.QuadPart = 0;
    st = ZwReadFile(h, NULL, NULL, NULL, &iosb, pOut, sizeof(*pOut), &off, NULL);
    ZwClose(h);
    if (NT_SUCCESS(st) && pOut->Magic != NA_MAGIC) return STATUS_INVALID_SIGNATURE;
    return st;
}

/* report the mapped mailbox VA (or the rejection) back to the client */
static void NaWriteHandoff(PNA_HANDOFF p) {
    UNICODE_STRING us;
    RtlInitUnicodeString(&us, kHandoffPath);
    OBJECT_ATTRIBUTES oa;
    InitializeObjectAttributes(&oa, &us, OBJ_CASE_INSENSITIVE | OBJ_KERNEL_HANDLE, NULL, NULL);
    HANDLE h = NULL;
    IO_STATUS_BLOCK iosb;
    NTSTATUS st = ZwCreateFile(&h, GENERIC_WRITE, &oa, &iosb, NULL, FILE_ATTRIBUTE_NORMAL,
                               FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, FILE_OPEN,
                               FILE_SYNCHRONOUS_IO_NONALERT | FILE_NON_DIRECTORY_FILE, NULL, 0);
    if (!NT_SUCCESS(st)) return;
    LARGE_INTEGER off;
    off.QuadPart = 0;
    ZwWriteFile(h, NULL, NULL, NULL, &iosb, p, sizeof(*p), &off, NULL);
    ZwClose(h);
}

static NTSTATUS NaDoHandshake(PNA_HANDOFF pH) {
    if (pH->Magic != NA_MAGIC || !pH->Pid || !pH->Key)
        return STATUS_INVALID_PARAMETER;
    if (pH->StructSize != (ULONG)sizeof(NA_CTX))
        return STATUS_REVISION_MISMATCH;

    /* the user mapping covers whole pages: keep the mailbox page-aligned and
       page-sized so adjacent pool allocations are not exposed to user mode */
    const SIZE_T ctxSize = (sizeof(NA_CTX) + PAGE_SIZE - 1) & ~(SIZE_T)(PAGE_SIZE - 1);
    PVOID raw = ExAllocatePool2(POOL_FLAG_NON_PAGED, ctxSize + PAGE_SIZE, NA_POOL_TAG);
    if (!raw) return STATUS_INSUFFICIENT_RESOURCES;
    PVOID pool = (PVOID)(((ULONG_PTR)raw + PAGE_SIZE - 1) & ~(ULONG_PTR)(PAGE_SIZE - 1));
    RtlZeroMemory(pool, ctxSize);
    PNA_CTX ctx = (PNA_CTX)pool;
    ctx->key = pH->Key;

    PMDL mdl = IoAllocateMdl(pool, (ULONG)ctxSize, FALSE, FALSE, NULL);
    if (!mdl) {
        ExFreePoolWithTag(raw, NA_POOL_TAG);
        return STATUS_INSUFFICIENT_RESOURCES;
    }
    __try { MmBuildMdlForNonPagedPool(mdl); }
    __except (EXCEPTION_EXECUTE_HANDLER) {
        IoFreeMdl(mdl);
        ExFreePoolWithTag(raw, NA_POOL_TAG);
        return GetExceptionCode();
    }

    PEPROCESS target;
    NTSTATUS st = PsLookupProcessByProcessId((HANDLE)(ULONG_PTR)pH->Pid, &target);
    if (!NT_SUCCESS(st)) {
        IoFreeMdl(mdl);
        ExFreePoolWithTag(raw, NA_POOL_TAG);
        return st;
    }

    /* a fixed address is impossible: the user mapping allocates its own VAD and
       raises STATUS_CONFLICTING_ADDRESSES over anything the client reserved.
       let the kernel pick, then hand the VA back through the handoff file. */
    KAPC_STATE apc;
    PVOID user = NULL;
    KeStackAttachProcess((PRKPROCESS)target, &apc);
    __try {
        user = MmMapLockedPagesSpecifyCache(mdl, UserMode, MmCached, NULL, FALSE, NormalPagePriority);
    } __except (EXCEPTION_EXECUTE_HANDLER) {
        user = NULL;
        st = GetExceptionCode();
    }
    KeUnstackDetachProcess(&apc);

    if (!user) {
        ObDereferenceObject(target);
        IoFreeMdl(mdl);
        ExFreePoolWithTag(raw, NA_POOL_TAG);
        return NT_SUCCESS(st) ? STATUS_INSUFFICIENT_RESOURCES : st;
    }

    g_ctx = ctx;
    g_mdl = mdl;
    g_userVa = user;
    g_key = pH->Key;

    InterlockedExchange(&g_active, 1);
    OBJECT_ATTRIBUTES oa;
    InitializeObjectAttributes(&oa, NULL, OBJ_KERNEL_HANDLE, NULL, NULL);
    HANDLE th = NULL;
    st = PsCreateSystemThread(&th, THREAD_ALL_ACCESS, &oa, NULL, NULL, NaWorker, NULL);
    if (!NT_SUCCESS(st)) {
        InterlockedExchange(&g_active, 0);
        KeStackAttachProcess((PRKPROCESS)target, &apc);
        MmUnmapLockedPages(user, mdl);
        KeUnstackDetachProcess(&apc);
        IoFreeMdl(mdl);
        ExFreePoolWithTag(raw, NA_POOL_TAG);
        ObDereferenceObject(target);
        g_ctx = NULL; g_mdl = NULL; g_userVa = NULL;
        return st;
    }
    ZwClose(th);
    ObDereferenceObject(target);

    pH->UserVa = (ULONGLONG)(ULONG_PTR)user;
    pH->State = NA_READY;
    pH->Status = 0;
    NaWriteHandoff(pH);

    InterlockedExchange((volatile LONG*)&ctx->ready, (LONG)NA_READY);
    return STATUS_SUCCESS;
}

static VOID NaHandshakeThread(PVOID unused) {
    UNREFERENCED_PARAMETER(unused);
    LARGE_INTEGER d;
    d.QuadPart = -500000LL;
    for (;;) {
        NA_HANDOFF h;
        RtlZeroMemory(&h, sizeof(h));
        if (NT_SUCCESS(NaReadHandoffOnce(&h)) && h.State == 0) {
            NTSTATUS st = NaDoHandshake(&h);
            if (NT_SUCCESS(st))
                PsTerminateSystemThread(STATUS_SUCCESS);
            h.UserVa = 0;
            h.State = NA_FAIL;
            h.Status = (ULONG)st;
            NaWriteHandoff(&h);
        }
        KeDelayExecutionThread(KernelMode, FALSE, &d);
    }
}

NTSTATUS DriverEntry(PDRIVER_OBJECT drv, PUNICODE_STRING reg) {
    UNREFERENCED_PARAMETER(drv);
    UNREFERENCED_PARAMETER(reg);
    if (g_ctx) return STATUS_ALREADY_REGISTERED;
    PVOID base = NaOwnBase();
    if (base) NaRegExc(base);   /* best effort: kd2 strips the header page */
    {
        UNICODE_STRING n;
        RtlInitUnicodeString(&n, L"PsGetProcessPeb");
        NaGetPebFn = (PFN_GetPeb)MmGetSystemRoutineAddress(&n);
    }
    OBJECT_ATTRIBUTES oa;
    InitializeObjectAttributes(&oa, NULL, OBJ_KERNEL_HANDLE, NULL, NULL);
    HANDLE th = NULL;
    NTSTATUS st = PsCreateSystemThread(&th, THREAD_ALL_ACCESS, &oa, NULL, NULL,
                                        NaHandshakeThread, NULL);
    if (NT_SUCCESS(st)) ZwClose(th);
    return st;
}