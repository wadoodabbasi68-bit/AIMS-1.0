"""Client for the AIMS ORBIT Ring-0 telemetry/protection driver."""
from __future__ import annotations

import ctypes
import os
from dataclasses import dataclass

DEVICE_PATH = r"\\.\AimsOrbitMonitor"
DEVICE_TYPE = 0x8337
METHOD_BUFFERED = 0
FILE_READ_DATA = 1
FILE_WRITE_DATA = 2
MAX_BATCH_EVENTS = 16
MAX_IMAGE_CHARS = 260
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

POLICY_AUDIT_PROCESS_HANDLES = 0x1
POLICY_AUDIT_THREAD_HANDLES = 0x2
POLICY_PROTECT_PROCESS_HANDLES = 0x4
POLICY_PROTECT_THREAD_HANDLES = 0x8
POLICY_VALID_MASK = 0xF

EVENT_PROCESS_CREATED = 1
EVENT_PROCESS_EXITED = 2
EVENT_IMAGE_LOADED = 3
EVENT_THREAD_CREATED = 4
EVENT_THREAD_EXITED = 5
EVENT_PROCESS_HANDLE = 6
EVENT_THREAD_HANDLE = 7
EVENT_TARGET_SELECTED = 8
EVENT_TARGET_CLEARED = 9

EVENT_FLAG_PROTECTION_APPLIED = 0x1
EVENT_FLAG_TRUSTED_REQUESTOR = 0x2
EVENT_FLAG_KERNEL_HANDLE = 0x4


def ctl_code(function: int, access: int) -> int:
    return (DEVICE_TYPE << 16) | (access << 14) | (function << 2) | METHOD_BUFFERED


IOCTL_QUERY_STATUS = ctl_code(0x800, FILE_READ_DATA)
IOCTL_SET_TARGET_PID = ctl_code(0x801, FILE_WRITE_DATA)
IOCTL_GET_EVENTS = ctl_code(0x802, FILE_READ_DATA)
IOCTL_SET_POLICY = ctl_code(0x803, FILE_WRITE_DATA)


class KernelMonitorError(RuntimeError):
    pass


@dataclass(frozen=True)
class DriverStatus:
    version: int
    target_pid: int
    pending_events: int
    flags: int
    dropped_events: int
    policy_flags: int
    ob_callback_status: int
    target_create_time: int
    last_sequence: int


@dataclass(frozen=True)
class RuntimeEvent:
    timestamp_100ns: int
    sequence: int
    image_base: int
    image_size: int
    event_type: int
    process_id: int
    parent_process_id: int
    thread_id: int
    source_process_id: int
    original_access: int
    final_desired_access: int
    object_kind: int
    flags: int
    image_name: str


class _Status(ctypes.Structure):
    _fields_ = [
        ("version", ctypes.c_uint32), ("target_pid", ctypes.c_uint32),
        ("pending_events", ctypes.c_uint32), ("flags", ctypes.c_uint32),
        ("dropped_events", ctypes.c_uint32), ("policy_flags", ctypes.c_uint32),
        ("ob_callback_status", ctypes.c_uint32), ("reserved", ctypes.c_uint32),
        ("target_create_time", ctypes.c_uint64), ("last_sequence", ctypes.c_uint64),
    ]


class _SetTargetPid(ctypes.Structure):
    _fields_ = [("target_pid", ctypes.c_uint32), ("reserved", ctypes.c_uint32),
                ("expected_create_time", ctypes.c_uint64)]


class _SetPolicy(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_uint32), ("reserved", ctypes.c_uint32)]


class _Event(ctypes.Structure):
    _fields_ = [
        ("timestamp", ctypes.c_uint64), ("sequence", ctypes.c_uint64),
        ("image_base", ctypes.c_uint64), ("image_size", ctypes.c_uint64),
        ("event_type", ctypes.c_uint32), ("process_id", ctypes.c_uint32),
        ("parent_process_id", ctypes.c_uint32), ("thread_id", ctypes.c_uint32),
        ("source_process_id", ctypes.c_uint32), ("original_access", ctypes.c_uint32),
        ("final_desired_access", ctypes.c_uint32), ("object_kind", ctypes.c_uint32),
        ("flags", ctypes.c_uint32), ("image_name", ctypes.c_uint16 * MAX_IMAGE_CHARS),
    ]


class _Batch(ctypes.Structure):
    _fields_ = [("count", ctypes.c_uint32), ("reserved", ctypes.c_uint32),
                ("events", _Event * MAX_BATCH_EVENTS)]


class KernelMonitorClient:
    def __init__(self) -> None:
        if os.name != "nt":
            raise KernelMonitorError("The kernel monitor client is available on Windows only.")
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32,
                                               ctypes.c_uint32, ctypes.c_void_p,
                                               ctypes.c_uint32, ctypes.c_uint32,
                                               ctypes.c_void_p]
        self._kernel32.CreateFileW.restype = ctypes.c_void_p
        self._kernel32.DeviceIoControl.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                                   ctypes.c_void_p, ctypes.c_uint32,
                                                   ctypes.c_void_p, ctypes.c_uint32,
                                                   ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
        self._kernel32.DeviceIoControl.restype = ctypes.c_int
        self._kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        self._kernel32.CloseHandle.restype = ctypes.c_int
        handle = self._kernel32.CreateFileW(DEVICE_PATH, 0xC0000000, 0, None, 3, 0, None)
        if handle == INVALID_HANDLE_VALUE or not handle:
            code = ctypes.get_last_error()
            raise KernelMonitorError(
                f"Cannot open {DEVICE_PATH} (Win32 {code}). Confirm the driver is installed/running "
                "and launch AIMS ORBIT elevated."
            )
        self._handle = handle

    @property
    def connected(self) -> bool:
        return bool(getattr(self, "_handle", None))

    def _ioctl(self, code: int, input_buffer=None, output_buffer=None) -> int:
        if not self.connected:
            raise KernelMonitorError("Driver device is not connected.")
        in_ptr = ctypes.byref(input_buffer) if input_buffer is not None else None
        in_size = ctypes.sizeof(input_buffer) if input_buffer is not None else 0
        out_ptr = ctypes.byref(output_buffer) if output_buffer is not None else None
        out_size = ctypes.sizeof(output_buffer) if output_buffer is not None else 0
        returned = ctypes.c_uint32()
        ok = self._kernel32.DeviceIoControl(self._handle, code, in_ptr, in_size,
                                            out_ptr, out_size, ctypes.byref(returned), None)
        if not ok:
            error = ctypes.get_last_error()
            raise KernelMonitorError(f"DeviceIoControl failed (Win32 {error}).")
        return returned.value

    def query_status(self) -> DriverStatus:
        result = _Status()
        self._ioctl(IOCTL_QUERY_STATUS, output_buffer=result)
        return DriverStatus(
            int(result.version), int(result.target_pid), int(result.pending_events), int(result.flags),
            int(result.dropped_events), int(result.policy_flags), int(result.ob_callback_status),
            int(result.target_create_time), int(result.last_sequence),
        )

    def set_target_pid(self, pid: int, expected_create_time: int | None = None) -> None:
        if not isinstance(pid, int) or pid < 0 or pid > 0xFFFFFFFF:
            raise ValueError("PID must be an unsigned 32-bit integer; use 0 to clear the target.")
        if expected_create_time is not None and (expected_create_time < 0 or expected_create_time > 0xFFFFFFFFFFFFFFFF):
            raise ValueError("Expected process creation time must be an unsigned 64-bit FILETIME.")
        create_time = int(expected_create_time or 0) if pid else 0
        request = _SetTargetPid(pid, 0, create_time)
        self._ioctl(IOCTL_SET_TARGET_PID, input_buffer=request)

    def set_policy(self, flags: int) -> None:
        if not isinstance(flags, int) or flags < 0 or flags & ~POLICY_VALID_MASK:
            raise ValueError("Unsupported protection policy flags.")
        request = _SetPolicy(flags, 0)
        self._ioctl(IOCTL_SET_POLICY, input_buffer=request)

    def get_events(self) -> list[RuntimeEvent]:
        batch = _Batch()
        transferred = self._ioctl(IOCTL_GET_EVENTS, output_buffer=batch)
        header_size = _Batch.events.offset
        event_size = ctypes.sizeof(_Event)
        count_by_bytes = max(0, (transferred - header_size) // event_size)
        count = min(int(batch.count), MAX_BATCH_EVENTS, count_by_bytes)
        events: list[RuntimeEvent] = []
        for item in batch.events[:count]:
            raw = bytes(item.image_name)
            name_bytes = bytearray()
            for i in range(0, len(raw), 2):
                pair = raw[i:i + 2]
                if pair == b"\x00\x00":
                    break
                name_bytes.extend(pair)
            image_name = name_bytes.decode("utf-16-le", errors="replace")
            events.append(RuntimeEvent(
                int(item.timestamp), int(item.sequence), int(item.image_base), int(item.image_size),
                int(item.event_type), int(item.process_id), int(item.parent_process_id),
                int(item.thread_id), int(item.source_process_id), int(item.original_access),
                int(item.final_desired_access), int(item.object_kind), int(item.flags), image_name,
            ))
        return events

    def close(self) -> None:
        if self.connected:
            self._kernel32.CloseHandle(self._handle)
            self._handle = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
