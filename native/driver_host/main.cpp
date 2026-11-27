#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <winsvc.h>
#include <filesystem>
#include <iostream>
#include <string>
#include <vector>
#include <cwchar>

namespace fs = std::filesystem;
static constexpr wchar_t kServiceName[] = L"AimsOrbitMonitor";
static constexpr wchar_t kDisplayName[] = L"AIMS ORBIT Runtime Monitor";

static void print_error(const wchar_t* operation, DWORD error = GetLastError()) {
    std::wcerr << operation << L" failed (Win32 " << error << L").\n";
}

static std::wstring full_path(const std::wstring& input) {
    DWORD needed = GetFullPathNameW(input.c_str(), 0, nullptr, nullptr);
    if (!needed) return {};
    std::vector<wchar_t> buffer(needed + 1);
    DWORD written = GetFullPathNameW(input.c_str(), static_cast<DWORD>(buffer.size()), buffer.data(), nullptr);
    if (!written || written >= buffer.size()) return {};
    return std::wstring(buffer.data(), written);
}

static SC_HANDLE open_scm(DWORD access) {
    SC_HANDLE scm = OpenSCManagerW(nullptr, nullptr, access);
    if (!scm) print_error(L"OpenSCManagerW");
    return scm;
}

static SC_HANDLE open_service(SC_HANDLE scm, DWORD access) {
    SC_HANDLE service = OpenServiceW(scm, kServiceName, access);
    if (!service) print_error(L"OpenServiceW");
    return service;
}

static bool wait_for_state(SC_HANDLE service, DWORD desired, DWORD timeoutMs = 20000) {
    const ULONGLONG deadline = GetTickCount64() + timeoutMs;
    do {
        SERVICE_STATUS_PROCESS status{};
        DWORD bytes = 0;
        if (!QueryServiceStatusEx(service, SC_STATUS_PROCESS_INFO,
                                  reinterpret_cast<LPBYTE>(&status), sizeof(status), &bytes)) {
            print_error(L"QueryServiceStatusEx");
            return false;
        }
        if (status.dwCurrentState == desired) return true;
        if (status.dwCurrentState == SERVICE_STOPPED && desired != SERVICE_STOPPED) {
            std::wcerr << L"Driver service stopped during transition; Win32 service exit code "
                       << status.dwWin32ExitCode << L", service-specific code "
                       << status.dwServiceSpecificExitCode << L".\n";
            return false;
        }
        Sleep(200);
    } while (GetTickCount64() < deadline);
    std::wcerr << L"Timed out waiting for service state " << desired << L".\n";
    return false;
}

static int install_driver(const std::wstring& inputPath) {
    std::wstring path = full_path(inputPath);
    if (path.empty() || !fs::is_regular_file(path)) {
        std::wcerr << L"Driver file does not exist or path is invalid: " << inputPath << L"\n";
        return 2;
    }
    if (_wcsicmp(fs::path(path).extension().c_str(), L".sys") != 0) {
        std::wcerr << L"Expected a .sys kernel driver file.\n";
        return 2;
    }

    SC_HANDLE scm = open_scm(SC_MANAGER_CONNECT | SC_MANAGER_CREATE_SERVICE);
    if (!scm) return 3;
    std::wstring binaryPath = L"\"" + path + L"\"";
    SC_HANDLE service = CreateServiceW(
        scm, kServiceName, kDisplayName, SERVICE_QUERY_STATUS | SERVICE_START | SERVICE_STOP | DELETE | SERVICE_CHANGE_CONFIG,
        SERVICE_KERNEL_DRIVER, SERVICE_DEMAND_START, SERVICE_ERROR_NORMAL,
        binaryPath.c_str(), nullptr, nullptr, nullptr, nullptr, nullptr);
    if (!service && GetLastError() == ERROR_SERVICE_EXISTS) {
        service = OpenServiceW(scm, kServiceName, SERVICE_QUERY_STATUS | SERVICE_START | SERVICE_STOP | DELETE | SERVICE_CHANGE_CONFIG);
        if (service && !ChangeServiceConfigW(service, SERVICE_KERNEL_DRIVER, SERVICE_DEMAND_START,
                                             SERVICE_ERROR_NORMAL, binaryPath.c_str(), nullptr,
                                             nullptr, nullptr, nullptr, nullptr, kDisplayName)) {
            print_error(L"ChangeServiceConfigW");
            CloseServiceHandle(service);
            service = nullptr;
        }
    }
    if (!service) {
        print_error(L"CreateServiceW");
        CloseServiceHandle(scm);
        return 4;
    }
    std::wcout << L"Driver service installed/updated: " << path << L"\n";
    CloseServiceHandle(service);
    CloseServiceHandle(scm);
    return 0;
}

static int start_driver() {
    SC_HANDLE scm = open_scm(SC_MANAGER_CONNECT);
    if (!scm) return 3;
    SC_HANDLE service = open_service(scm, SERVICE_QUERY_STATUS | SERVICE_START);
    if (!service) { CloseServiceHandle(scm); return 4; }
    if (!StartServiceW(service, 0, nullptr)) {
        DWORD error = GetLastError();
        if (error != ERROR_SERVICE_ALREADY_RUNNING) {
            print_error(L"StartServiceW", error);
            CloseServiceHandle(service); CloseServiceHandle(scm); return 5;
        }
    }
    bool ok = wait_for_state(service, SERVICE_RUNNING);
    if (ok) std::wcout << L"AIMS ORBIT driver is RUNNING.\n";
    CloseServiceHandle(service); CloseServiceHandle(scm);
    return ok ? 0 : 6;
}

static int stop_driver() {
    SC_HANDLE scm = open_scm(SC_MANAGER_CONNECT);
    if (!scm) return 3;
    SC_HANDLE service = open_service(scm, SERVICE_QUERY_STATUS | SERVICE_STOP);
    if (!service) { CloseServiceHandle(scm); return 4; }
    SERVICE_STATUS status{};
    if (!ControlService(service, SERVICE_CONTROL_STOP, &status)) {
        DWORD error = GetLastError();
        if (error != ERROR_SERVICE_NOT_ACTIVE) {
            print_error(L"ControlService(STOP)", error);
            CloseServiceHandle(service); CloseServiceHandle(scm); return 5;
        }
    }
    bool ok = wait_for_state(service, SERVICE_STOPPED);
    if (ok) std::wcout << L"AIMS ORBIT driver is STOPPED.\n";
    CloseServiceHandle(service); CloseServiceHandle(scm);
    return ok ? 0 : 6;
}

static int remove_driver() {
    SC_HANDLE scm = open_scm(SC_MANAGER_CONNECT);
    if (!scm) return 3;
    SC_HANDLE service = open_service(scm, SERVICE_QUERY_STATUS | SERVICE_STOP | DELETE);
    if (!service) { CloseServiceHandle(scm); return 4; }
    SERVICE_STATUS status{};
    if (ControlService(service, SERVICE_CONTROL_STOP, &status)) {
        if (!wait_for_state(service, SERVICE_STOPPED)) {
            CloseServiceHandle(service); CloseServiceHandle(scm); return 5;
        }
    }
    if (!DeleteService(service)) {
        DWORD error = GetLastError();
        if (error != ERROR_SERVICE_MARKED_FOR_DELETE) {
            print_error(L"DeleteService", error);
            CloseServiceHandle(service); CloseServiceHandle(scm); return 6;
        }
    }
    std::wcout << L"AIMS ORBIT driver service removed.\n";
    CloseServiceHandle(service); CloseServiceHandle(scm);
    return 0;
}

static int show_status() {
    SC_HANDLE scm = open_scm(SC_MANAGER_CONNECT);
    if (!scm) return 3;
    SC_HANDLE service = open_service(scm, SERVICE_QUERY_STATUS);
    if (!service) { CloseServiceHandle(scm); return 4; }
    SERVICE_STATUS_PROCESS status{};
    DWORD bytes = 0;
    if (!QueryServiceStatusEx(service, SC_STATUS_PROCESS_INFO,
                              reinterpret_cast<LPBYTE>(&status), sizeof(status), &bytes)) {
        print_error(L"QueryServiceStatusEx");
        CloseServiceHandle(service); CloseServiceHandle(scm); return 5;
    }
    const wchar_t* state = L"UNKNOWN";
    switch (status.dwCurrentState) {
    case SERVICE_STOPPED: state = L"STOPPED"; break;
    case SERVICE_START_PENDING: state = L"START_PENDING"; break;
    case SERVICE_STOP_PENDING: state = L"STOP_PENDING"; break;
    case SERVICE_RUNNING: state = L"RUNNING"; break;
    case SERVICE_CONTINUE_PENDING: state = L"CONTINUE_PENDING"; break;
    case SERVICE_PAUSE_PENDING: state = L"PAUSE_PENDING"; break;
    case SERVICE_PAUSED: state = L"PAUSED"; break;
    }
    std::wcout << kServiceName << L": " << state << L" | PID " << status.dwProcessId << L"\n";
    CloseServiceHandle(service); CloseServiceHandle(scm);
    return 0;
}

static void usage() {
    std::wcout << L"AIMS ORBIT Driver Host\n"
               << L"  AimsOrbitDriverHost.exe install <path-to-AimsOrbitMonitor.sys>\n"
               << L"  AimsOrbitDriverHost.exe start\n"
               << L"  AimsOrbitDriverHost.exe stop\n"
               << L"  AimsOrbitDriverHost.exe status\n"
               << L"  AimsOrbitDriverHost.exe remove\n";
}

int wmain(int argc, wchar_t** argv) {
    if (argc < 2) { usage(); return 1; }
    if (_wcsicmp(argv[1], L"install") == 0 && argc == 3) return install_driver(argv[2]);
    if (_wcsicmp(argv[1], L"start") == 0 && argc == 2) return start_driver();
    if (_wcsicmp(argv[1], L"stop") == 0 && argc == 2) return stop_driver();
    if (_wcsicmp(argv[1], L"status") == 0 && argc == 2) return show_status();
    if (_wcsicmp(argv[1], L"remove") == 0 && argc == 2) return remove_driver();
    usage(); return 1;
}
