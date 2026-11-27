"""Python wrapper around Windows' native NtLoadDriver/NtUnloadDriver APIs.

This is a native OS driver-load lifecycle, not a PE manual mapper. The current
Game Runtime image is built from driver/runtime/AimsOrbitGameRuntime.vcxproj.
The main Studio workflow expects the user's existing driver-loading workflow.
"""
from __future__ import annotations

import ctypes
import os
from pathlib import Path


class DriverLoadError(RuntimeError):
    pass


class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_ushort),
        ("MaximumLength", ctypes.c_ushort),
        ("Buffer", ctypes.c_wchar_p),
    ]


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", ctypes.c_uint32), ("HighPart", ctypes.c_int32)]


class _LUID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Luid", _LUID), ("Attributes", ctypes.c_uint32)]


class _TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [("PrivilegeCount", ctypes.c_uint32), ("Privileges", _LUID_AND_ATTRIBUTES * 1)]


def _require_windows_admin():
    if os.name != "nt":
        raise DriverLoadError("Native driver loading is available on Windows only.")
    try:
        import ctypes.wintypes
        if not ctypes.windll.shell32.IsUserAnAdmin():
            raise DriverLoadError("Restart AIMS ORBIT with Administrator privileges.")
    except AttributeError as exc:
        raise DriverLoadError("Could not query Windows elevation state.") from exc


def _enable_load_driver_privilege() -> None:
    """Enable SeLoadDriverPrivilege in this process token for NtLoadDriver."""
    if os.name != "nt":
        raise DriverLoadError("Native driver loading is available on Windows only.")
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    token = ctypes.c_void_p()
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    advapi32.OpenProcessToken.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.OpenProcessToken.restype = ctypes.c_int
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0020 | 0x0008, ctypes.byref(token)):
        raise DriverLoadError(f"OpenProcessToken failed (Win32 {ctypes.get_last_error()}).")
    try:
        luid = _LUID()
        advapi32.LookupPrivilegeValueW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.POINTER(_LUID)]
        advapi32.LookupPrivilegeValueW.restype = ctypes.c_int
        if not advapi32.LookupPrivilegeValueW(None, "SeLoadDriverPrivilege", ctypes.byref(luid)):
            raise DriverLoadError(f"LookupPrivilegeValueW failed (Win32 {ctypes.get_last_error()}).")
        privileges = _TOKEN_PRIVILEGES()
        privileges.PrivilegeCount = 1
        privileges.Privileges[0].Luid = luid
        privileges.Privileges[0].Attributes = 0x00000002  # SE_PRIVILEGE_ENABLED
        advapi32.AdjustTokenPrivileges.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(_TOKEN_PRIVILEGES),
            ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p
        ]
        advapi32.AdjustTokenPrivileges.restype = ctypes.c_int
        ctypes.set_last_error(0)
        if not advapi32.AdjustTokenPrivileges(token, 0, ctypes.byref(privileges), 0, None, None):
            raise DriverLoadError(f"AdjustTokenPrivileges failed (Win32 {ctypes.get_last_error()}).")
        error = ctypes.get_last_error()
        if error == 1300:  # ERROR_NOT_ALL_ASSIGNED
            raise DriverLoadError("SeLoadDriverPrivilege is not assigned to this account.")
    finally:
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle(token)


def _unicode_string(text: str):
    buffer = ctypes.create_unicode_buffer(text)
    value = _UNICODE_STRING()
    value.Length = len(text) * 2
    value.MaximumLength = value.Length + 2
    value.Buffer = ctypes.cast(buffer, ctypes.c_wchar_p)
    return value, buffer


class NtDriverLoader:
    """Register an existing .sys image and request loading through NtLoadDriver."""

    def __init__(self, service_name: str = "AimsOrbitGameRuntime"):
        if not service_name or any(ch in service_name for ch in "\\/:*?\"<>|"):
            raise ValueError("Invalid driver service name.")
        self.service_name = service_name
        self.registry_path = rf"SYSTEM\CurrentControlSet\Services\{service_name}"
        self.nt_path = rf"\Registry\Machine\System\CurrentControlSet\Services\{service_name}"

    def prepare(self, image_path: str | os.PathLike[str]) -> Path:
        _require_windows_admin()
        import winreg

        path = Path(image_path).expanduser().resolve()
        if not path.is_file() or path.suffix.casefold() != ".sys":
            raise DriverLoadError(f"Driver image not found or not a .sys file: {path}")
        with winreg.CreateKeyEx(
            winreg.HKEY_LOCAL_MACHINE, self.registry_path, 0,
            winreg.KEY_SET_VALUE | getattr(winreg, "KEY_WOW64_64KEY", 0),
        ) as key:
            winreg.SetValueEx(key, "Type", 0, winreg.REG_DWORD, 1)  # SERVICE_KERNEL_DRIVER
            winreg.SetValueEx(key, "Start", 0, winreg.REG_DWORD, 3)  # demand start
            winreg.SetValueEx(key, "ErrorControl", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(key, "ImagePath", 0, winreg.REG_EXPAND_SZ, "\\??\\" + str(path))
        return path

    def _call_nt(self, export: str) -> None:
        _require_windows_admin()
        _enable_load_driver_privilege()
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
        fn = getattr(ntdll, export)
        fn.argtypes = [ctypes.POINTER(_UNICODE_STRING)]
        fn.restype = ctypes.c_long
        unicode, keepalive = _unicode_string(self.nt_path)
        status = int(fn(ctypes.byref(unicode)))
        if status < 0:
            converter = getattr(ntdll, "RtlNtStatusToDosError", None)
            win_error = int(converter(status)) if converter else status & 0xFFFFFFFF
            raise DriverLoadError(f"{export} failed: NTSTATUS 0x{status & 0xFFFFFFFF:08X}, Win32 {win_error}.")

    def load(self, image_path: str | os.PathLike[str]) -> Path:
        path = self.prepare(image_path)
        self._call_nt("NtLoadDriver")
        return path

    def unload(self) -> None:
        self._call_nt("NtUnloadDriver")

    def remove_registration(self) -> None:
        _require_windows_admin()
        import winreg
        try:
            winreg.DeleteKey(winreg.HKEY_LOCAL_MACHINE, self.registry_path)
        except FileNotFoundError:
            pass
