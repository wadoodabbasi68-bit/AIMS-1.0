#pragma once

/* Shared user/kernel wire contract. Keep fixed-width and C-compatible. */
#define AIMS_DEVICE_TYPE 0x8337
#define AIMS_IOCTL_METHOD 0
#define AIMS_FILE_READ_DATA  0x0001
#define AIMS_FILE_WRITE_DATA 0x0002
#define AIMS_CTL_CODE(DeviceType, Function, Method, Access) \
    (((DeviceType) << 16) | ((Access) << 14) | ((Function) << 2) | (Method))

#define IOCTL_AIMS_QUERY_STATUS \
    AIMS_CTL_CODE(AIMS_DEVICE_TYPE, 0x800, AIMS_IOCTL_METHOD, AIMS_FILE_READ_DATA)
#define IOCTL_AIMS_SET_TARGET_PID \
    AIMS_CTL_CODE(AIMS_DEVICE_TYPE, 0x801, AIMS_IOCTL_METHOD, AIMS_FILE_WRITE_DATA)
#define IOCTL_AIMS_GET_EVENTS \
    AIMS_CTL_CODE(AIMS_DEVICE_TYPE, 0x802, AIMS_IOCTL_METHOD, AIMS_FILE_READ_DATA)
#define IOCTL_AIMS_SET_POLICY \
    AIMS_CTL_CODE(AIMS_DEVICE_TYPE, 0x803, AIMS_IOCTL_METHOD, AIMS_FILE_WRITE_DATA)

#define AIMS_DRIVER_VERSION 0x00030000UL
#define AIMS_MAX_IMAGE_CHARS 260
#define AIMS_MAX_BATCH_EVENTS 16

/* AIMS_DRIVER_STATUS.Flags */
#define AIMS_STATUS_PROCESS_CALLBACK 0x00000001UL
#define AIMS_STATUS_IMAGE_CALLBACK   0x00000002UL
#define AIMS_STATUS_THREAD_CALLBACK  0x00000004UL
#define AIMS_STATUS_OBJECT_CALLBACK  0x00000008UL

/* AIMS_SET_POLICY.Flags */
#define AIMS_POLICY_AUDIT_PROCESS_HANDLES   0x00000001UL
#define AIMS_POLICY_AUDIT_THREAD_HANDLES    0x00000002UL
#define AIMS_POLICY_PROTECT_PROCESS_HANDLES 0x00000004UL
#define AIMS_POLICY_PROTECT_THREAD_HANDLES  0x00000008UL
#define AIMS_POLICY_VALID_MASK (AIMS_POLICY_AUDIT_PROCESS_HANDLES | \
                                AIMS_POLICY_AUDIT_THREAD_HANDLES | \
                                AIMS_POLICY_PROTECT_PROCESS_HANDLES | \
                                AIMS_POLICY_PROTECT_THREAD_HANDLES)

/* AIMS_RUNTIME_EVENT.Flags */
#define AIMS_EVENT_FLAG_PROTECTION_APPLIED 0x00000001UL
#define AIMS_EVENT_FLAG_TRUSTED_REQUESTOR  0x00000002UL
#define AIMS_EVENT_FLAG_KERNEL_HANDLE      0x00000004UL

#define AIMS_OBJECT_PROCESS 1UL
#define AIMS_OBJECT_THREAD  2UL

typedef struct _AIMS_DRIVER_STATUS {
    unsigned long Version;
    unsigned long TargetPid;
    unsigned long PendingEvents;
    unsigned long Flags;
    unsigned long DroppedEvents;
    unsigned long PolicyFlags;
    unsigned long ObCallbackStatus;
    unsigned long Reserved;
    unsigned long long TargetCreateTime;
    unsigned long long LastSequence;
} AIMS_DRIVER_STATUS, *PAIMS_DRIVER_STATUS;

typedef struct _AIMS_SET_TARGET_PID {
    unsigned long TargetPid;                 /* 0 clears target */
    unsigned long Reserved;
    unsigned long long ExpectedCreateTime;   /* Windows FILETIME, 100-ns units */
} AIMS_SET_TARGET_PID, *PAIMS_SET_TARGET_PID;

typedef struct _AIMS_SET_POLICY {
    unsigned long Flags;
    unsigned long Reserved;
} AIMS_SET_POLICY, *PAIMS_SET_POLICY;

typedef enum _AIMS_EVENT_TYPE {
    AimsEventProcessCreated = 1,
    AimsEventProcessExited = 2,
    AimsEventImageLoaded = 3,
    AimsEventThreadCreated = 4,
    AimsEventThreadExited = 5,
    AimsEventProcessHandle = 6,
    AimsEventThreadHandle = 7,
    AimsEventTargetSelected = 8,
    AimsEventTargetCleared = 9
} AIMS_EVENT_TYPE;

typedef struct _AIMS_RUNTIME_EVENT {
    unsigned long long Timestamp;             /* KeQueryInterruptTime, 100-ns units */
    unsigned long long Sequence;
    unsigned long long ImageBase;
    unsigned long long ImageSize;
    unsigned long Type;
    unsigned long ProcessId;
    unsigned long ParentProcessId;
    unsigned long ThreadId;
    unsigned long SourceProcessId;
    unsigned long OriginalAccess;
    unsigned long FinalDesiredAccess;
    unsigned long ObjectKind;
    unsigned long Flags;
    unsigned short ImageName[AIMS_MAX_IMAGE_CHARS];
} AIMS_RUNTIME_EVENT, *PAIMS_RUNTIME_EVENT;

typedef struct _AIMS_EVENT_BATCH {
    unsigned long Count;
    unsigned long Reserved;
    AIMS_RUNTIME_EVENT Events[AIMS_MAX_BATCH_EVENTS];
} AIMS_EVENT_BATCH, *PAIMS_EVENT_BATCH;
