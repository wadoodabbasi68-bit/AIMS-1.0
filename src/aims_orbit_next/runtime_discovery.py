"""AIMS ORBIT Windows process discovery and read-only runtime session.

Uses documented Win32/PSAPI APIs (EnumProcesses, OpenProcess,
EnumProcessModulesEx, ReadProcessMemory). No manual driver mapping, injection,
process hiding, kernel memory access, or target writes are performed.
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import struct
from dataclasses import dataclass
from pathlib import Path


class RuntimeDiscoveryError(RuntimeError):
    """A process/module inventory or read-only attach operation failed."""


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    name: str
    path: str
    architecture: str
    creation_time: int | None


@dataclass(frozen=True)
class ModuleInfo:
    pid: int
    name: str
    path: str
    base: int
    size: int


@dataclass(frozen=True)
class FileFingerprint:
    path: str
    size: int
    sha256: str
    pe_timestamp: int | None
    pe_machine: int | None
    pe_image_base: int | None = None


def identity_matches(expected: ProcessInfo, current: ProcessInfo) -> bool:
    """Reject PID reuse when a process creation timestamp is available."""
    if expected.pid != current.pid:
        return False
    if expected.creation_time is not None and current.creation_time is not None:
        return expected.creation_time == current.creation_time
    return expected.path.casefold() == current.path.casefold()


def format_address(value: int) -> str:
    return f"0x{value:016X}"


def fingerprint_file(path: str | os.PathLike[str]) -> FileFingerprint:
    """Hash a local module file and read basic PE identity when it is a PE."""
    file_path = Path(path)
    if not file_path.is_file():
        raise RuntimeDiscoveryError(f"Module file is not accessible: {file_path}")
    digest = hashlib.sha256()
    size = 0
    with file_path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    timestamp = None
    machine = None
    image_base = None
    try:
        with file_path.open("rb") as stream:
            head = stream.read(8192)
        if len(head) >= 0x40 and head[:2] == b"MZ":
            pe_offset = struct.unpack_from("<I", head, 0x3C)[0]
            optional = pe_offset + 24
            if pe_offset + 12 <= len(head) and head[pe_offset:pe_offset + 4] == b"PE\0\0":
                machine, timestamp = struct.unpack_from("<HI", head, pe_offset + 4)
                magic = struct.unpack_from("<H", head, optional)[0]
                if magic == 0x20B and optional + 32 <= len(head):
                    image_base = struct.unpack_from("<Q", head, optional + 24)[0]
                elif magic == 0x10B and optional + 32 <= len(head):
                    image_base = struct.unpack_from("<I", head, optional + 28)[0]
    except (OSError, struct.error):
        pass
    return FileFingerprint(str(file_path), size, digest.hexdigest(), timestamp, machine, image_base)


# Win32 declarations. Kept lazy so offline helpers/tests run on non-Windows hosts.
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
LIST_MODULES_ALL = 0x03
MAX_PATH = 260
MAX_RVA_READ = 256
STILL_ACTIVE = 259


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]


class _MODULEINFO(ctypes.Structure):
    _fields_ = [
        ("lpBaseOfDll", ctypes.c_void_p),
        ("SizeOfImage", ctypes.c_ulong),
        ("EntryPoint", ctypes.c_void_p),
    ]


def _filetime_value(value: _FILETIME) -> int:
    return (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)


def module_rva_address(module: ModuleInfo, rva: int, length: int) -> int:
    """Validate a bounded read strictly within a selected loaded module."""
    if rva < 0 or length <= 0 or length > MAX_RVA_READ:
        raise RuntimeDiscoveryError(f"RVA read length must be 1..{MAX_RVA_READ} bytes.")
    if rva >= module.size or rva + length > module.size:
        raise RuntimeDiscoveryError(
            f"RVA range 0x{rva:X}..0x{rva + length:X} exceeds {module.name} image size 0x{module.size:X}."
        )
    if module.base <= 0:
        raise RuntimeDiscoveryError("Selected module has an invalid base address.")
    return module.base + rva


def _require_windows():
    if os.name != "nt":
        raise RuntimeDiscoveryError("Live process attachment is available on Windows only.")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)

    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.QueryFullProcessImageNameW.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong)
    ]
    kernel32.QueryFullProcessImageNameW.restype = ctypes.c_int
    kernel32.GetProcessTimes.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME)
    ]
    kernel32.GetProcessTimes.restype = ctypes.c_int
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.ReadProcessMemory.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t)
    ]
    kernel32.ReadProcessMemory.restype = ctypes.c_int
    kernel32.VirtualQueryEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                        ctypes.POINTER(_MEMORY_BASIC_INFORMATION), ctypes.c_size_t]
    kernel32.VirtualQueryEx.restype = ctypes.c_size_t
    if hasattr(kernel32, "IsWow64Process2"):
        kernel32.IsWow64Process2.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_ushort), ctypes.POINTER(ctypes.c_ushort)
        ]
        kernel32.IsWow64Process2.restype = ctypes.c_int
    else:
        kernel32.IsWow64Process.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        kernel32.IsWow64Process.restype = ctypes.c_int

    psapi.EnumProcesses.argtypes = [ctypes.POINTER(ctypes.c_ulong), ctypes.c_ulong,
                                    ctypes.POINTER(ctypes.c_ulong)]
    psapi.EnumProcesses.restype = ctypes.c_int
    psapi.EnumProcessModulesEx.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong), ctypes.c_ulong
    ]
    psapi.EnumProcessModulesEx.restype = ctypes.c_int
    psapi.GetModuleInformation.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                           ctypes.POINTER(_MODULEINFO), ctypes.c_ulong]
    psapi.GetModuleInformation.restype = ctypes.c_int
    psapi.GetModuleFileNameExW.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                           ctypes.c_wchar_p, ctypes.c_ulong]
    psapi.GetModuleFileNameExW.restype = ctypes.c_ulong
    psapi.GetModuleBaseNameW.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                         ctypes.c_wchar_p, ctypes.c_ulong]
    psapi.GetModuleBaseNameW.restype = ctypes.c_ulong
    return kernel32, psapi


def _query_process_info(kernel32, pid: int) -> ProcessInfo | None:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        capacity = ctypes.c_ulong(32768)
        buffer = ctypes.create_unicode_buffer(capacity.value)
        path = ""
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(capacity)):
            path = buffer.value
        created, exited, kernel_time, user_time = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
        creation_time = None
        if kernel32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                    ctypes.byref(kernel_time), ctypes.byref(user_time)):
            creation_time = _filetime_value(created)
        architecture = "Unknown"
        is_wow64_process2 = getattr(kernel32, "IsWow64Process2", None)
        if is_wow64_process2 is not None:
            process_machine, native_machine = ctypes.c_ushort(), ctypes.c_ushort()
            if is_wow64_process2(handle, ctypes.byref(process_machine), ctypes.byref(native_machine)):
                machine = process_machine.value or native_machine.value
                architecture = {0x8664: "x64", 0xAA64: "ARM64", 0x014C: "x86", 0x01C4: "ARM"}.get(
                    machine, f"Unknown (0x{machine:04X})"
                )
        else:
            wow64 = ctypes.c_int()
            if kernel32.IsWow64Process(handle, ctypes.byref(wow64)):
                architecture = "x86 (WOW64)" if wow64.value else "Native"
        name = Path(path).name if path else f"PID {pid}"
        return ProcessInfo(pid, name, path, architecture, creation_time)
    finally:
        kernel32.CloseHandle(handle)


def enumerate_processes() -> list[ProcessInfo]:
    """Enumerate processes using PSAPI EnumProcesses, not Toolhelp snapshots."""
    kernel32, psapi = _require_windows()
    capacity = 4096
    while True:
        pids = (ctypes.c_ulong * capacity)()
        needed = ctypes.c_ulong()
        if not psapi.EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(needed)):
            raise RuntimeDiscoveryError(f"PSAPI process enumeration failed (Win32 {ctypes.get_last_error()}).")
        count = needed.value // ctypes.sizeof(ctypes.c_ulong)
        if needed.value < ctypes.sizeof(pids):
            break
        capacity *= 2
        if capacity > 131072:
            raise RuntimeDiscoveryError("PSAPI returned an unexpectedly large process list.")
    rows = []
    for pid in pids[:count]:
        if pid:
            info = _query_process_info(kernel32, int(pid))
            if info is not None:
                rows.append(info)
    return sorted(rows, key=lambda item: (item.name.casefold(), item.pid))


def _enumerate_modules_for_handle(kernel32, psapi, handle, pid: int) -> list[ModuleInfo]:
    capacity = 256
    while True:
        handles = (ctypes.c_void_p * capacity)()
        needed = ctypes.c_ulong()
        ok = psapi.EnumProcessModulesEx(handle, handles, ctypes.sizeof(handles),
                                        ctypes.byref(needed), LIST_MODULES_ALL)
        if not ok:
            code = ctypes.get_last_error()
            raise RuntimeDiscoveryError(
                f"PSAPI module enumeration for PID {pid} failed (Win32 {code}). "
                "Check process architecture and PROCESS_QUERY_INFORMATION/PROCESS_VM_READ access."
            )
        count = needed.value // ctypes.sizeof(ctypes.c_void_p)
        if needed.value <= ctypes.sizeof(handles):
            break
        capacity = count + 64
        if capacity > 32768:
            raise RuntimeDiscoveryError("Target returned an unexpectedly large module list.")
    rows: list[ModuleInfo] = []
    for hmodule in handles[:count]:
        mi = _MODULEINFO()
        if not psapi.GetModuleInformation(handle, hmodule, ctypes.byref(mi), ctypes.sizeof(mi)):
            continue
        path_buf = ctypes.create_unicode_buffer(32768)
        name_buf = ctypes.create_unicode_buffer(1024)
        psapi.GetModuleFileNameExW(handle, hmodule, path_buf, len(path_buf))
        psapi.GetModuleBaseNameW(handle, hmodule, name_buf, len(name_buf))
        rows.append(ModuleInfo(
            pid=pid,
            name=name_buf.value or Path(path_buf.value).name,
            path=path_buf.value,
            base=int(mi.lpBaseOfDll or 0),
            size=int(mi.SizeOfImage),
        ))
    return sorted(rows, key=lambda item: (item.name.casefold(), item.base))




class _MEMORY_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", ctypes.c_ulong),
        ("PartitionId", ctypes.c_ushort),
        ("_pad", ctypes.c_ushort),
        ("RegionSize", ctypes.c_size_t),
        ("State", ctypes.c_ulong),
        ("Protect", ctypes.c_ulong),
        ("Type", ctypes.c_ulong),
    ]


@dataclass(frozen=True)
class PointerScanResult:
    pointer: int
    instances: tuple[int, ...]
    bytes_scanned: int
    regions_scanned: int
    read_failures: int
    truncated: bool


class RuntimeSession:
    """A live, read-only Windows process session tied to a verified PID identity."""

    def __init__(self, process: ProcessInfo):
        kernel32, psapi = _require_windows()
        current = _query_process_info(kernel32, process.pid)
        if current is None or not identity_matches(process, current):
            raise RuntimeDiscoveryError("Target process exited or PID was reused before attachment.")
        handle = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, process.pid)
        if not handle:
            code = ctypes.get_last_error()
            raise RuntimeDiscoveryError(
                f"OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ) failed (Win32 {code}). "
                "The game may require the same user/elevation level or may deny external read access."
            )
        self._kernel32 = kernel32
        self._psapi = psapi
        self._handle = handle
        self.process = current
        try:
            # Re-read identity through the opened handle to close the PID-reuse race.
            opened = _query_process_info(kernel32, process.pid)
            if opened is None or not identity_matches(process, opened):
                raise RuntimeDiscoveryError("Target identity changed during attachment.")
            self.process = opened
            self.modules = _enumerate_modules_for_handle(kernel32, psapi, handle, process.pid)
        except Exception:
            self.close()
            raise

    @property
    def attached(self) -> bool:
        return bool(self._handle)

    def refresh_modules(self) -> list[ModuleInfo]:
        if not self._handle:
            raise RuntimeDiscoveryError("No live process handle is open.")
        self.modules = _enumerate_modules_for_handle(
            self._kernel32, self._psapi, self._handle, self.process.pid
        )
        return list(self.modules)

    def read_address(self, address: int, length: int) -> bytes:
        """Read a bounded byte range from the attached process address space."""
        if not self._handle:
            raise RuntimeDiscoveryError("No live process handle is open.")
        if address < 0x10000 or length <= 0 or length > 1024 * 1024:
            raise RuntimeDiscoveryError("Address read must be 1..1048576 bytes at a user-mode address.")
        data = ctypes.create_string_buffer(length)
        transferred = ctypes.c_size_t()
        ok = self._kernel32.ReadProcessMemory(
            self._handle, ctypes.c_void_p(address), data, length, ctypes.byref(transferred)
        )
        if not ok or transferred.value != length:
            code = ctypes.get_last_error()
            raise RuntimeDiscoveryError(
                f"ReadProcessMemory at {format_address(address)} failed/partial "
                f"(Win32 {code}, {transferred.value}/{length} bytes)."
            )
        return data.raw[:length]

    def scan_pointer_instances(
        self, pointer: int, *, max_bytes: int = 512 * 1024 * 1024,
        max_hits: int = 10000, chunk_size: int = 1024 * 1024,
    ) -> PointerScanResult:
        """Search committed private readable regions for 8-byte object headers.

        This is a bounded diagnostic scan. A hit means the first qword equals
        the supplied class pointer; callers must still validate candidate objects.
        """
        if not self._handle:
            raise RuntimeDiscoveryError("No live process handle is open.")
        if pointer < 0x10000 or pointer > 0x00007FFFFFFFFFFF:
            raise RuntimeDiscoveryError("Class pointer is not a canonical user-mode address.")
        if max_bytes < 8 or max_bytes > 2 * 1024 * 1024 * 1024:
            raise ValueError("max_bytes must be between 8 bytes and 2 GiB")
        if max_hits < 1 or max_hits > 100000:
            raise ValueError("max_hits must be between 1 and 100000")
        if chunk_size < 0x1000 or chunk_size > 4 * 1024 * 1024:
            raise ValueError("chunk_size must be between 4 KiB and 4 MiB")

        MEM_COMMIT = 0x1000
        MEM_PRIVATE = 0x20000
        PAGE_NOACCESS = 0x01
        PAGE_GUARD = 0x100
        readable = {0x02, 0x04, 0x08, 0x20, 0x40, 0x80}
        pattern = struct.pack("<Q", pointer)
        cursor = 0x10000
        address_limit = 0x00007FFFFFFFFFFF
        total = regions = failures = 0
        hits: list[int] = []
        truncated = False

        while cursor < address_limit and total < max_bytes and len(hits) < max_hits:
            mbi = _MEMORY_BASIC_INFORMATION()
            queried = self._kernel32.VirtualQueryEx(
                self._handle, ctypes.c_void_p(cursor), ctypes.byref(mbi), ctypes.sizeof(mbi)
            )
            if not queried:
                # VirtualQueryEx returns zero beyond the process address-space limit.
                break
            base = int(mbi.BaseAddress or 0)
            size = int(mbi.RegionSize or 0)
            end = base + size
            if not size or end <= cursor:
                cursor += 0x10000
                continue
            protect = int(mbi.Protect)
            base_protect = protect & 0xFF
            can_read = (protect & PAGE_GUARD) == 0 and base_protect != PAGE_NOACCESS and base_protect in readable
            if int(mbi.State) == MEM_COMMIT and int(mbi.Type) == MEM_PRIVATE and can_read:
                regions += 1
                pos = max(cursor, base)
                while pos < end and total < max_bytes and len(hits) < max_hits:
                    amount = min(chunk_size, end - pos, max_bytes - total)
                    if amount < 8:
                        break
                    buf = ctypes.create_string_buffer(amount)
                    transferred = ctypes.c_size_t()
                    ok = self._kernel32.ReadProcessMemory(
                        self._handle, ctypes.c_void_p(pos), buf, amount, ctypes.byref(transferred)
                    )
                    got = int(transferred.value)
                    total += amount
                    if not ok or got != amount:
                        failures += 1
                    if got >= 8:
                        data = buf.raw[:got]
                        search_at = 0
                        while len(hits) < max_hits:
                            found = data.find(pattern, search_at)
                            if found < 0:
                                break
                            absolute = pos + found
                            if absolute % 8 == 0:
                                hits.append(absolute)
                            search_at = found + 1
                    pos += amount
                if total >= max_bytes or len(hits) >= max_hits:
                    truncated = True
                    break
            cursor = end
        return PointerScanResult(pointer, tuple(hits), total, regions, failures, truncated)

    def read_module_rva(self, module_name: str, rva: int, length: int = 16) -> bytes:
        """Read at most 256 bytes from a validated RVA inside a loaded module."""
        if not self._handle:
            raise RuntimeDiscoveryError("No live process handle is open.")
        module = next((m for m in self.modules if m.name.casefold() == module_name.casefold()), None)
        if module is None:
            raise RuntimeDiscoveryError(f"Module is not loaded in the attached process: {module_name}")
        address = module_rva_address(module, rva, length)
        data = ctypes.create_string_buffer(length)
        transferred = ctypes.c_size_t()
        ok = self._kernel32.ReadProcessMemory(
            self._handle, ctypes.c_void_p(address), data, length, ctypes.byref(transferred)
        )
        if not ok or transferred.value != length:
            code = ctypes.get_last_error()
            raise RuntimeDiscoveryError(
                f"ReadProcessMemory at {format_address(address)} failed/partial "
                f"(Win32 {code}, {transferred.value}/{length} bytes)."
            )
        return data.raw[:length]

    def close(self) -> None:
        if getattr(self, "_handle", None):
            self._kernel32.CloseHandle(self._handle)
            self._handle = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()


def enumerate_modules(pid: int) -> list[ModuleInfo]:
    """Enumerate modules using PSAPI after opening a read-only process handle."""
    if pid <= 0:
        raise ValueError("PID must be positive")
    rows = next((p for p in enumerate_processes() if p.pid == pid), None)
    if rows is None:
        raise RuntimeDiscoveryError(f"PID {pid} is no longer visible.")
    with RuntimeSession(rows) as session:
        return list(session.modules)
