"""AIMS ORBIT shared-memory request/response channel for the game runtime.

A single bootstrap DeviceIoControl pins the caller's buffer and references two
caller-owned event objects. All later attach/status/read traffic uses the shared
buffer. The protocol is intentionally one-request-at-a-time and supports up to
128 bounded reads per batch, with a 64 KiB total payload ceiling.
"""
from __future__ import annotations

import ctypes
import os
import threading
import time
from dataclasses import dataclass
from typing import Iterable, Sequence


DEVICE_PATH = r"\\.\AimsOrbitGameRuntime"
IOCTL_REGISTER_CHANNEL = 0x8338A400
IOCTL_UNREGISTER_CHANNEL = 0x8338A404
CHANNEL_MAGIC = 0x534D4941
CHANNEL_VERSION = 2
MAX_READS = 128
MAX_READ_BYTES = 4096
DATA_CAPACITY = 65536
MAX_BATCH_BYTES = 65536

CMD_PING = 1
CMD_ATTACH_GAME = 2
CMD_DETACH_GAME = 3
CMD_QUERY_STATUS = 4
CMD_READ_BATCH = 5

FLAG_GAMEASSEMBLY_SEEN = 0x1
FLAG_TARGET_ATTACHED = 0x2


class RuntimeChannelError(RuntimeError):
    """The shared driver channel could not be opened or used."""


class _ReadRange(ctypes.Structure):
    _fields_ = [
        ("Address", ctypes.c_uint64),
        ("Length", ctypes.c_uint32),
        ("DataOffset", ctypes.c_uint32),
    ]


class _ReadResult(ctypes.Structure):
    _fields_ = [("Status", ctypes.c_int32), ("BytesRead", ctypes.c_uint32)]


class _Request(ctypes.Structure):
    _fields_ = [
        ("Sequence", ctypes.c_int64),
        ("Command", ctypes.c_uint32),
        ("Count", ctypes.c_uint32),
        ("ProcessId", ctypes.c_uint32),
        ("Reserved0", ctypes.c_uint32),
        ("CreationTime", ctypes.c_uint64),
        ("ModuleBase", ctypes.c_uint64),
        ("ModuleSize", ctypes.c_uint64),
        ("Ranges", _ReadRange * MAX_READS),
    ]


class _Response(ctypes.Structure):
    _fields_ = [
        ("CompletedSequence", ctypes.c_int64),
        ("Status", ctypes.c_int32),
        ("Count", ctypes.c_uint32),
        ("TotalBytes", ctypes.c_uint32),
        ("Flags", ctypes.c_uint32),
        ("ProcessId", ctypes.c_uint32),
        ("Reserved0", ctypes.c_uint32),
        ("CreationTime", ctypes.c_uint64),
        ("ModuleBase", ctypes.c_uint64),
        ("ModuleSize", ctypes.c_uint64),
        ("Results", _ReadResult * MAX_READS),
        ("Data", ctypes.c_ubyte * DATA_CAPACITY),
    ]


class _SharedChannel(ctypes.Structure):
    _fields_ = [
        ("Magic", ctypes.c_uint32),
        ("Version", ctypes.c_uint32),
        ("Request", _Request),
        ("Response", _Response),
    ]


class _RegisterChannel(ctypes.Structure):
    _fields_ = [
        ("UserBuffer", ctypes.c_uint64),
        ("BufferSize", ctypes.c_uint32),
        ("Reserved", ctypes.c_uint32),
        ("RequestEventHandle", ctypes.c_uint64),
        ("ResponseEventHandle", ctypes.c_uint64),
    ]


@dataclass(frozen=True)
class RuntimeChannelStatus:
    flags: int
    process_id: int
    creation_time: int
    module_base: int
    module_size: int

    @property
    def gameassembly_seen(self) -> bool:
        return bool(self.flags & FLAG_GAMEASSEMBLY_SEEN)

    @property
    def target_attached(self) -> bool:
        return bool(self.flags & FLAG_TARGET_ATTACHED)


# ABI assertions run on every platform, including Linux build/test workers.
assert ctypes.sizeof(_ReadRange) == 16
assert ctypes.sizeof(_ReadResult) == 8
assert ctypes.sizeof(_Request) == 2096
assert ctypes.sizeof(_Response) == 66616
assert ctypes.sizeof(_SharedChannel) == 68720
assert ctypes.sizeof(_RegisterChannel) == 32


class SharedMemoryRuntimeChannel:
    """Windows client for ``\\Device\\AimsOrbitGameRuntime``.

    The shared buffer is caller-owned virtual memory. The driver locks its pages
    with an MDL and maps them into system space. Request/response notifications
    use auto-reset events; the driver performs bounded read batches in a worker
    thread at PASSIVE_LEVEL.
    """

    def __init__(self, device_path: str = DEVICE_PATH, timeout_ms: int = 5000):
        if os.name != "nt":
            raise RuntimeChannelError("The live shared-memory driver channel requires Windows.")
        self.device_path = device_path
        self.timeout_ms = max(100, int(timeout_ms))
        self._lock = threading.RLock()
        self._sequence = 0
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._configure_api()
        self._device = None
        self._request_event = None
        self._response_event = None
        self._buffer = None
        self._shared: _SharedChannel | None = None
        self._registered = False
        self._faulted: str | None = None
        self._open_and_register()

    def _configure_api(self) -> None:
        k32 = self._kernel32
        k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                    ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                    ctypes.c_void_p]
        k32.CreateFileW.restype = ctypes.c_void_p
        k32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
        k32.CreateEventW.restype = ctypes.c_void_p
        k32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_uint32]
        k32.VirtualAlloc.restype = ctypes.c_void_p
        k32.VirtualFree.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32]
        k32.VirtualFree.restype = ctypes.c_int
        k32.DeviceIoControl.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                                        ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
                                        ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
        k32.DeviceIoControl.restype = ctypes.c_int
        k32.SetEvent.argtypes = [ctypes.c_void_p]
        k32.SetEvent.restype = ctypes.c_int
        k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        k32.WaitForSingleObject.restype = ctypes.c_uint32
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        exchange = getattr(k32, "InterlockedExchange64", None)
        compare = getattr(k32, "InterlockedCompareExchange64", None)
        if exchange is None or compare is None:
            raise RuntimeChannelError("Windows Interlocked 64-bit primitives are unavailable.")
        exchange.argtypes = [ctypes.POINTER(ctypes.c_int64), ctypes.c_int64]
        exchange.restype = ctypes.c_int64
        compare.argtypes = [ctypes.POINTER(ctypes.c_int64), ctypes.c_int64, ctypes.c_int64]
        compare.restype = ctypes.c_int64
        self._exchange64 = exchange
        self._compare_exchange64 = compare

    def _last_error(self, operation: str) -> RuntimeChannelError:
        code = ctypes.get_last_error()
        return RuntimeChannelError(f"{operation} failed (Win32 {code}).")

    def _open_and_register(self) -> None:
        k32 = self._kernel32
        invalid = ctypes.c_void_p(-1).value
        self._device = k32.CreateFileW(self.device_path, 0xC0000000, 0, None, 3, 0x80, None)
        if self._device in (None, invalid):
            self._device = None
            raise self._last_error(f"Open {self.device_path}; load AimsOrbitGameRuntime first")

        self._request_event = k32.CreateEventW(None, False, False, None)
        self._response_event = k32.CreateEventW(None, False, False, None)
        if not self._request_event or not self._response_event:
            self.close()
            raise self._last_error("CreateEventW")

        # MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE.
        self._buffer = k32.VirtualAlloc(None, ctypes.sizeof(_SharedChannel), 0x3000, 0x04)
        if not self._buffer:
            self.close()
            raise self._last_error("VirtualAlloc shared channel")
        self._shared = _SharedChannel.from_address(self._buffer)
        self._shared.Magic = CHANNEL_MAGIC
        self._shared.Version = CHANNEL_VERSION

        registration = _RegisterChannel(
            int(self._buffer), ctypes.sizeof(_SharedChannel), 0,
            int(self._request_event), int(self._response_event),
        )
        returned = ctypes.c_uint32()
        ok = k32.DeviceIoControl(
            self._device, IOCTL_REGISTER_CHANNEL, ctypes.byref(registration),
            ctypes.sizeof(registration), None, 0, ctypes.byref(returned), None,
        )
        if not ok:
            error = self._last_error("Register shared-memory channel")
            self.close()
            raise error
        self._registered = True
        if self._shared.Magic != CHANNEL_MAGIC or self._shared.Version != CHANNEL_VERSION:
            self.close()
            raise RuntimeChannelError("Driver returned an incompatible shared-channel ABI.")

    def _send(self, command: int, *, pid: int = 0, creation_time: int = 0,
              module_base: int = 0, module_size: int = 0, ranges: Sequence[tuple[int, int]] = ()) -> _Response:
        with self._lock:
            if not self._registered or self._shared is None:
                raise RuntimeChannelError("Shared channel is not registered.")
            if self._faulted is not None:
                raise RuntimeChannelError(
                    f"Shared channel is desynchronized ({self._faulted}); disconnect and reconnect it."
                )
            if len(ranges) > MAX_READS:
                raise RuntimeChannelError(f"A batch supports at most {MAX_READS} reads.")
            request = self._shared.Request
            request.Command = int(command)
            request.Count = len(ranges)
            request.ProcessId = int(pid)
            request.Reserved0 = 0
            request.CreationTime = int(creation_time)
            request.ModuleBase = int(module_base)
            request.ModuleSize = int(module_size)

            data_offset = 0
            for index, (address, length) in enumerate(ranges):
                if address < 0x10000 or length <= 0 or length > MAX_READ_BYTES:
                    raise RuntimeChannelError("Read ranges must be user-mode addresses and 1..4096 bytes.")
                if data_offset + length > DATA_CAPACITY:
                    raise RuntimeChannelError("Read batch exceeds the shared data capacity.")
                request.Ranges[index].Address = int(address)
                request.Ranges[index].Length = int(length)
                request.Ranges[index].DataOffset = data_offset
                data_offset += length
            for index in range(len(ranges), MAX_READS):
                request.Ranges[index].Address = 0
                request.Ranges[index].Length = 0
                request.Ranges[index].DataOffset = 0

            self._sequence += 1
            sequence = self._sequence
            self._exchange64(ctypes.byref(request, _Request.Sequence.offset), sequence)
            if not self._kernel32.SetEvent(self._request_event):
                raise self._last_error("SetEvent request")

            deadline = time.monotonic() + self.timeout_ms / 1000.0
            while True:
                remaining = max(0, int((deadline - time.monotonic()) * 1000))
                wait = self._kernel32.WaitForSingleObject(self._response_event, remaining)
                if wait == 0x102:
                    self._faulted = "response timeout"
                    raise RuntimeChannelError("Timed out waiting for the kernel runtime response; reconnect the channel.")
                if wait != 0:
                    self._faulted = f"wait result 0x{wait:X}"
                    raise self._last_error("WaitForSingleObject response")
                completed = self._compare_exchange64(
                    ctypes.byref(self._shared.Response, _Response.CompletedSequence.offset), 0, 0
                )
                if completed == sequence:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeChannelError("Kernel signalled an unrelated/stale response sequence.")

            # Copy the fixed response struct so the caller cannot observe mutation
            # after the lock is released and another request begins.
            snapshot = _Response.from_buffer_copy(self._shared.Response)
            return snapshot

    def ping(self) -> None:
        response = self._send(CMD_PING)
        if response.Status != 0:
            raise RuntimeChannelError(f"Driver ping failed (NTSTATUS 0x{response.Status & 0xFFFFFFFF:08X}).")

    def attach_game(self, pid: int, creation_time: int, module_base: int, module_size: int) -> RuntimeChannelStatus:
        response = self._send(CMD_ATTACH_GAME, pid=pid, creation_time=creation_time,
                              module_base=module_base, module_size=module_size)
        if response.Status != 0:
            raise RuntimeChannelError(
                f"Driver rejected game attachment (NTSTATUS 0x{response.Status & 0xFFFFFFFF:08X}). "
                "The driver must observe GameAssembly.dll after it starts."
            )
        return RuntimeChannelStatus(response.Flags, response.ProcessId, response.CreationTime,
                                    response.ModuleBase, response.ModuleSize)

    def query_status(self) -> RuntimeChannelStatus:
        response = self._send(CMD_QUERY_STATUS)
        if response.Status != 0:
            raise RuntimeChannelError(f"Status query failed (NTSTATUS 0x{response.Status & 0xFFFFFFFF:08X}).")
        return RuntimeChannelStatus(response.Flags, response.ProcessId, response.CreationTime,
                                    response.ModuleBase, response.ModuleSize)

    def detach_game(self) -> None:
        response = self._send(CMD_DETACH_GAME)
        if response.Status != 0:
            raise RuntimeChannelError(f"Detach failed (NTSTATUS 0x{response.Status & 0xFFFFFFFF:08X}).")

    def read_batch(self, ranges: Sequence[tuple[int, int]]) -> list[bytes]:
        if not ranges:
            return []
        if len(ranges) > MAX_READS or sum(length for _, length in ranges) > MAX_BATCH_BYTES:
            raise RuntimeChannelError("Invalid read batch size.")
        response = self._send(CMD_READ_BATCH, ranges=ranges)
        if response.Status != 0:
            raise RuntimeChannelError(
                f"Kernel batch request failed (NTSTATUS 0x{response.Status & 0xFFFFFFFF:08X})."
            )
        if response.Count != len(ranges):
            raise RuntimeChannelError(
                f"Kernel returned {response.Count} results for {len(ranges)} requested ranges."
            )
        results: list[bytes] = []
        offset = 0
        for index, (_, length) in enumerate(ranges):
            result = response.Results[index]
            if result.Status != 0 or result.BytesRead != length:
                raise RuntimeChannelError(
                    f"Kernel read {index} failed (NTSTATUS 0x{result.Status & 0xFFFFFFFF:08X}, "
                    f"{result.BytesRead}/{length} bytes)."
                )
            start = offset
            results.append(bytes(response.Data[start:start + length]))
            offset += length
        return results

    def read_address(self, address: int, length: int) -> bytes:
        if address < 0x10000 or length <= 0 or length > 1024 * 1024:
            raise RuntimeChannelError("Address read must be 1..1048576 bytes at a user-mode address.")
        result = bytearray()
        cursor = address
        remaining = length
        while remaining:
            current_batch: list[tuple[int, int]] = []
            amount_in_batch = 0
            while remaining and len(current_batch) < MAX_READS:
                size = min(MAX_READ_BYTES, remaining, MAX_BATCH_BYTES - amount_in_batch)
                current_batch.append((cursor, size))
                cursor += size
                remaining -= size
                amount_in_batch += size
            result.extend(b"".join(self.read_batch(current_batch)))
        return bytes(result)

    def close(self) -> None:
        # Serialize teardown with _send(): the driver must finish its current
        # request before the event handles or caller-owned shared buffer vanish.
        with self._lock:
            # Unregister causes the driver to stop its worker and unmap/unlock
            # pages before the user allocation is released.
            if getattr(self, "_device", None):
                if getattr(self, "_registered", False):
                    returned = ctypes.c_uint32()
                    self._kernel32.DeviceIoControl(
                        self._device, IOCTL_UNREGISTER_CHANNEL, None, 0, None, 0,
                        ctypes.byref(returned), None,
                    )
                    self._registered = False
                self._kernel32.CloseHandle(self._device)
                self._device = None
            if getattr(self, "_buffer", None):
                self._kernel32.VirtualFree(self._buffer, 0, 0x8000)  # MEM_RELEASE
                self._buffer = None
                self._shared = None
            for attr in ("_request_event", "_response_event"):
                handle = getattr(self, attr, None)
                if handle:
                    self._kernel32.CloseHandle(handle)
                    setattr(self, attr, None)

    def __enter__(self) -> "SharedMemoryRuntimeChannel":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
