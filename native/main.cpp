#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <bcrypt.h>
#include <filesystem>
#include <fstream>
#include <string>
#include <vector>
#include <sstream>
#include <algorithm>
#include <cwctype>

#pragma comment(lib, "bcrypt.lib")
namespace fs = std::filesystem;

static void fail(const std::wstring& message) {
    MessageBoxW(nullptr, message.c_str(), L"AIMS ORBIT Loader", MB_ICONERROR | MB_OK);
}

static std::wstring module_dir() {
    std::vector<wchar_t> buf(32768);
    DWORD n = GetModuleFileNameW(nullptr, buf.data(), static_cast<DWORD>(buf.size()));
    if (!n || n >= buf.size()) return L"";
    return fs::path(std::wstring(buf.data(), n)).parent_path().wstring();
}

static std::wstring trim(std::wstring s) {
    const auto first = s.find_first_not_of(L" \t\r\n");
    if (first == std::wstring::npos) return L"";
    const auto last = s.find_last_not_of(L" \t\r\n");
    return s.substr(first, last - first + 1);
}

static bool sha256_file(const fs::path& path, std::wstring& hex_out) {
    BCRYPT_ALG_HANDLE alg = nullptr;
    BCRYPT_HASH_HANDLE hash = nullptr;
    DWORD obj_len = 0, got = 0, hash_len = 0;
    std::vector<UCHAR> object, digest;
    HANDLE file = INVALID_HANDLE_VALUE;
    bool ok = false;

    if (BCryptOpenAlgorithmProvider(&alg, BCRYPT_SHA256_ALGORITHM, nullptr, 0) < 0) goto cleanup;
    if (BCryptGetProperty(alg, BCRYPT_OBJECT_LENGTH, reinterpret_cast<PUCHAR>(&obj_len), sizeof(obj_len), &got, 0) < 0) goto cleanup;
    if (BCryptGetProperty(alg, BCRYPT_HASH_LENGTH, reinterpret_cast<PUCHAR>(&hash_len), sizeof(hash_len), &got, 0) < 0) goto cleanup;
    object.resize(obj_len);
    digest.resize(hash_len);
    if (BCryptCreateHash(alg, &hash, object.data(), obj_len, nullptr, 0, 0) < 0) goto cleanup;
    file = CreateFileW(path.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING, FILE_FLAG_SEQUENTIAL_SCAN, nullptr);
    if (file == INVALID_HANDLE_VALUE) goto cleanup;
    {
        std::vector<UCHAR> buffer(1024 * 1024);
        for (;;) {
            DWORD read_n = 0;
            const BOOL read_ok = ReadFile(file, buffer.data(), static_cast<DWORD>(buffer.size()), &read_n, nullptr);
            if (!read_ok) {
                if (GetLastError() == ERROR_HANDLE_EOF) break;
                goto cleanup;
            }
            if (read_n == 0) break;
            if (BCryptHashData(hash, buffer.data(), read_n, 0) < 0) goto cleanup;
        }
    }
    if (BCryptFinishHash(hash, digest.data(), hash_len, 0) < 0) goto cleanup;
    {
        static const wchar_t* digits = L"0123456789abcdef";
        hex_out.clear();
        for (UCHAR b : digest) {
            hex_out.push_back(digits[(b >> 4) & 0xF]);
            hex_out.push_back(digits[b & 0xF]);
        }
    }
    ok = true;
cleanup:
    if (file != INVALID_HANDLE_VALUE) CloseHandle(file);
    if (hash) BCryptDestroyHash(hash);
    if (alg) BCryptCloseAlgorithmProvider(alg, 0);
    return ok;
}

static bool verify_manifest(const fs::path& root, std::wstring& why) {
    const fs::path manifest = root / L"manifest.sha256";
    std::wifstream in(manifest);
    if (!in) { why = L"manifest.sha256 is missing."; return false; }
    std::wstring line;
    unsigned checked = 0;
    while (std::getline(in, line)) {
        line = trim(line);
        if (line.empty() || line[0] == L'#') continue;
        if (line.size() < 66) { why = L"Malformed manifest line."; return false; }
        std::wstring expected = line.substr(0, 64);
        std::wstring rel = trim(line.substr(64));
        if (rel.empty() || rel.find(L"..") != std::wstring::npos || fs::path(rel).is_absolute()) {
            why = L"Unsafe relative path in manifest."; return false;
        }
        fs::path target = root / fs::path(rel);
        std::error_code ec;
        fs::path canonical_root = fs::weakly_canonical(root, ec);
        if (ec) { why = L"Could not canonicalize application folder."; return false; }
        fs::path canonical_target = fs::weakly_canonical(target, ec);
        if (ec) { why = L"Could not canonicalize manifest file path."; return false; }
        fs::path relative_check = canonical_target.lexically_relative(canonical_root);
        if (relative_check.empty() || relative_check.is_absolute() ||
            (!relative_check.empty() && *relative_check.begin() == L"..")) {
            why = L"Manifest path escapes the application folder."; return false;
        }
        std::wstring actual;
        if (!fs::is_regular_file(target) || !sha256_file(target, actual)) {
            why = L"Missing or unreadable file: " + rel; return false;
        }
        std::transform(expected.begin(), expected.end(), expected.begin(), towlower);
        if (actual != expected) {
            why = L"Integrity check failed for: " + rel;
            return false;
        }
        ++checked;
    }
    if (checked < 3) { why = L"Manifest does not list the expected core and dump files."; return false; }
    return true;
}

static std::wstring quote_arg(const std::wstring& arg) {
    std::wstring out = L"\"";
    unsigned slashes = 0;
    for (wchar_t c : arg) {
        if (c == L'\\') { ++slashes; continue; }
        if (c == L'\"') {
            out.append(slashes * 2 + 1, L'\\');
            out.push_back(c);
            slashes = 0;
            continue;
        }
        out.append(slashes, L'\\');
        slashes = 0;
        out.push_back(c);
    }
    out.append(slashes * 2, L'\\');
    out.push_back(L'\"');
    return out;
}

int WINAPI wWinMain(HINSTANCE, HINSTANCE, PWSTR, int) {
    const std::wstring root_str = module_dir();
    if (root_str.empty()) { fail(L"Could not determine the loader folder."); return 2; }
    const fs::path root(root_str);

    std::wstring reason;
    if (!verify_manifest(root, reason)) { fail(L"AIMS ORBIT integrity verification failed.\n\n" + reason); return 3; }

    const fs::path core = root / L"src" / L"aims_orbit_core.py";
    const fs::path venv_pythonw = root / L".venv" / L"Scripts" / L"pythonw.exe";
    const fs::path venv_python = root / L".venv" / L"Scripts" / L"python.exe";
    fs::path python;
    if (fs::is_regular_file(venv_pythonw)) python = venv_pythonw;
    else if (fs::is_regular_file(venv_python)) python = venv_python;
    else {
        wchar_t found[MAX_PATH]{};
        if (SearchPathW(nullptr, L"pythonw.exe", nullptr, MAX_PATH, found, nullptr)) python = found;
        else if (SearchPathW(nullptr, L"python.exe", nullptr, MAX_PATH, found, nullptr)) python = found;
    }
    if (python.empty() || !fs::is_regular_file(core)) {
        fail(L"Python runtime or AIMS ORBIT core was not found.\n\nRun setup.bat once, then launch again.");
        return 4;
    }

    HANDLE job = CreateJobObjectW(nullptr, nullptr);
    if (!job) { fail(L"Could not create a process containment job."); return 5; }
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION limits{};
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_ACTIVE_PROCESS;
    limits.BasicLimitInformation.ActiveProcessLimit = 1;
    limits.ProcessMemoryLimit = static_cast<SIZE_T>(2ULL * 1024ULL * 1024ULL * 1024ULL);
    limits.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_PROCESS_MEMORY;
    if (!SetInformationJobObject(job, JobObjectExtendedLimitInformation, &limits, sizeof(limits))) {
        CloseHandle(job); fail(L"Could not configure process containment."); return 6;
    }

    std::wstring command = quote_arg(python.wstring()) + L" " + quote_arg(core.wstring());
    STARTUPINFOW si{}; si.cb = sizeof(si);
    PROCESS_INFORMATION pi{};
    std::wstring cwd = root.wstring();
    std::vector<wchar_t> cmd(command.begin(), command.end()); cmd.push_back(L'\0');
    BOOL created = CreateProcessW(python.c_str(), cmd.data(), nullptr, nullptr, FALSE,
                                  CREATE_SUSPENDED | CREATE_NO_WINDOW, nullptr, cwd.c_str(), &si, &pi);
    if (!created) {
        CloseHandle(job); fail(L"Could not start the AIMS ORBIT core. Windows error: " + std::to_wstring(GetLastError())); return 7;
    }
    if (!AssignProcessToJobObject(job, pi.hProcess)) {
        const DWORD error = GetLastError();
        TerminateProcess(pi.hProcess, 8);
        CloseHandle(pi.hThread); CloseHandle(pi.hProcess); CloseHandle(job);
        fail(L"The core could not be assigned to its containment job.\nWindows error: " + std::to_wstring(error));
        return 8;
    }
    if (ResumeThread(pi.hThread) == static_cast<DWORD>(-1)) {
        TerminateJobObject(job, 9);
        CloseHandle(pi.hThread); CloseHandle(pi.hProcess); CloseHandle(job);
        fail(L"Could not resume the AIMS ORBIT core.");
        return 9;
    }
    CloseHandle(pi.hThread);
    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD exit_code = 0; GetExitCodeProcess(pi.hProcess, &exit_code);
    CloseHandle(pi.hProcess);
    CloseHandle(job); // kill-on-close guarantees no surviving child process in this job.
    return static_cast<int>(exit_code);
}
