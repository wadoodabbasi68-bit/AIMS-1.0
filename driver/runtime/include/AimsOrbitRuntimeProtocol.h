#pragma once

/*
 * AIMS ORBIT Game Runtime shared-memory protocol.
 *
 * One IOCTL registers a caller-owned, MDL-pinned shared channel and two events.
 * All subsequent game-runtime requests/replies travel through the shared buffer; protocol v2 expands a batch to 128 ranges.
 * This replaces RRTool's per-operation METHOD_BUFFERED transport for this runtime.
 */

/* This is a kernel-only ABI header. Define the marker after including ntifs.h.
 * WDK-native types avoid pulling user-mode stdint/vcruntime headers into the
 * kernel translation unit, where their CRT macros collide with WDK headers. */
#ifndef AIMS_RUNTIME_KERNEL_TYPES
#error AIMS_RUNTIME_KERNEL_TYPES must be defined after including ntifs.h
#endif
typedef UCHAR      AIMS_UINT8;
typedef ULONG      AIMS_UINT32;
typedef LONG       AIMS_INT32;
typedef ULONGLONG  AIMS_UINT64;
typedef LONGLONG   AIMS_INT64;

#define AIMS_RUNTIME_DEVICE_TYPE       0x8338
#define AIMS_RUNTIME_IOCTL_METHOD     0
#define AIMS_RUNTIME_FILE_ANY_ACCESS  0
#define AIMS_RUNTIME_CTL_CODE(t, f, m, a) (((t) << 16) | ((a) << 14) | ((f) << 2) | (m))

#define IOCTL_AIMS_RUNTIME_REGISTER_CHANNEL \
    AIMS_RUNTIME_CTL_CODE(AIMS_RUNTIME_DEVICE_TYPE, 0x900, AIMS_RUNTIME_IOCTL_METHOD, 0x0002)
#define IOCTL_AIMS_RUNTIME_UNREGISTER_CHANNEL \
    AIMS_RUNTIME_CTL_CODE(AIMS_RUNTIME_DEVICE_TYPE, 0x901, AIMS_RUNTIME_IOCTL_METHOD, 0x0002)

#define AIMS_RUNTIME_CHANNEL_MAGIC       0x534D4941UL /* "AIMS" */
#define AIMS_RUNTIME_CHANNEL_VERSION     2UL
#define AIMS_RUNTIME_MAX_READS           128UL
#define AIMS_RUNTIME_MAX_READ_BYTES      4096UL
#define AIMS_RUNTIME_DATA_CAPACITY       65536UL
#define AIMS_RUNTIME_MAX_BATCH_BYTES     65536UL

#define AIMS_RUNTIME_CMD_PING             1UL
#define AIMS_RUNTIME_CMD_ATTACH_GAME      2UL
#define AIMS_RUNTIME_CMD_DETACH_GAME      3UL
#define AIMS_RUNTIME_CMD_QUERY_STATUS     4UL
#define AIMS_RUNTIME_CMD_READ_BATCH       5UL

#define AIMS_RUNTIME_FLAG_GAMEASSEMBLY_SEEN 0x00000001UL
#define AIMS_RUNTIME_FLAG_TARGET_ATTACHED   0x00000002UL

/*
 * The registration request is the only recurring DeviceIoControl contract.
 * UserBuffer must belong to the process opening the device. Event handles are
 * referenced in that same process context. The buffer is pinned by an MDL.
 */
typedef struct _AIMS_RUNTIME_REGISTER_CHANNEL {
    AIMS_UINT64 UserBuffer;
    AIMS_UINT32 BufferSize;
    AIMS_UINT32 Reserved;
    AIMS_UINT64 RequestEventHandle;
    AIMS_UINT64 ResponseEventHandle;
} AIMS_RUNTIME_REGISTER_CHANNEL;

typedef struct _AIMS_RUNTIME_READ_RANGE {
    AIMS_UINT64 Address;
    AIMS_UINT32 Length;
    AIMS_UINT32 DataOffset;
} AIMS_RUNTIME_READ_RANGE;

typedef struct _AIMS_RUNTIME_READ_RESULT {
    AIMS_INT32 Status;
    AIMS_UINT32 BytesRead;
} AIMS_RUNTIME_READ_RESULT;

typedef struct _AIMS_RUNTIME_REQUEST {
    volatile AIMS_INT64 Sequence;
    AIMS_UINT32 Command;
    AIMS_UINT32 Count;
    AIMS_UINT32 ProcessId;
    AIMS_UINT32 Reserved0;
    AIMS_UINT64 CreationTime;
    AIMS_UINT64 ModuleBase;
    AIMS_UINT64 ModuleSize;
    AIMS_RUNTIME_READ_RANGE Ranges[AIMS_RUNTIME_MAX_READS];
} AIMS_RUNTIME_REQUEST;

typedef struct _AIMS_RUNTIME_RESPONSE {
    volatile AIMS_INT64 CompletedSequence;
    AIMS_INT32 Status;
    AIMS_UINT32 Count;
    AIMS_UINT32 TotalBytes;
    AIMS_UINT32 Flags;
    AIMS_UINT32 ProcessId;
    AIMS_UINT32 Reserved0;
    AIMS_UINT64 CreationTime;
    AIMS_UINT64 ModuleBase;
    AIMS_UINT64 ModuleSize;
    AIMS_RUNTIME_READ_RESULT Results[AIMS_RUNTIME_MAX_READS];
    AIMS_UINT8 Data[AIMS_RUNTIME_DATA_CAPACITY];
} AIMS_RUNTIME_RESPONSE;

typedef struct _AIMS_RUNTIME_SHARED_CHANNEL {
    AIMS_UINT32 Magic;
    AIMS_UINT32 Version;
    AIMS_RUNTIME_REQUEST Request;
    AIMS_RUNTIME_RESPONSE Response;
} AIMS_RUNTIME_SHARED_CHANNEL, *PAIMS_RUNTIME_SHARED_CHANNEL;

/* ABI size assertions live in AimsOrbitGameRuntime.c via WDK C_ASSERT. */
