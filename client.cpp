#include <windows.h>
#include <tlhelp32.h>
#include <cstdio>
#include <cstring>
#include <cstdarg>
#include <conio.h>
#include <string>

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

struct NaItem { ULONGLONG addr; ULONG off; ULONG size; };
struct NaRegion { ULONGLONG base, size; ULONG state, protect, type, pad; };
struct NaCtx {
    volatile LONG seq;
    volatile LONG seq_out;
    volatile ULONG ready;
    ULONG key, cmd, pid, size, count, total, protect;
    ULONGLONG addr;
    LONG status;
    NaRegion region;
    NaItem items[NA_BATCH_MAX];
    UCHAR data[NA_MAX_XFER];
};
struct NaHandoff {
    ULONG Magic;
    ULONG Key;
    ULONG Pid;
    ULONG StructSize;
    ULONGLONG UserVa;   // driver fills in
    ULONG State;        // 0 pending, NA_READY mapped, NA_FAIL rejected
    ULONG Status;       // NTSTATUS on NA_FAIL
};

static wchar_t kHandoffDir[MAX_PATH]  = L"C:\\Windows\\Temp\\nvcache";
static wchar_t kHandoffPath[MAX_PATH] = L"C:\\Windows\\Temp\\nvcache\\a.dat";
static NaCtx* g_ctx = nullptr;

static HANDLE g_con = INVALID_HANDLE_VALUE;
static const WORD C_DEF  = FOREGROUND_RED | FOREGROUND_GREEN | FOREGROUND_BLUE;
static const WORD C_OK   = FOREGROUND_GREEN | FOREGROUND_INTENSITY;
static const WORD C_FAIL = FOREGROUND_RED   | FOREGROUND_INTENSITY;
static const WORD C_WARN = FOREGROUND_RED   | FOREGROUND_GREEN | FOREGROUND_INTENSITY;
static const WORD C_INFO = FOREGROUND_GREEN | FOREGROUND_BLUE  | FOREGROUND_INTENSITY;
static const WORD C_DIM  = FOREGROUND_INTENSITY;

static void Col(WORD c) { if (g_con != INVALID_HANDLE_VALUE) SetConsoleTextAttribute(g_con, c); }
static void Reset() { Col(C_DEF); }
static void PrintLine() {
    Col(C_DIM);
    printf("+==========================================================+\n");
    Reset();
}
static void StepBegin(int n, int tot, const char* desc) {
    Col(C_INFO); printf(" [%d/%d] ", n, tot); Reset();
    printf("%-44s ", desc);
    fflush(stdout);
}
static void StepOK(const char* detail = nullptr) {
    Col(C_OK); printf("[  OK  ]"); Reset();
    if (detail) printf("  %s", detail);
    printf("\n");
}
static void StepFail(const char* why) {
    Col(C_FAIL); printf("[ FAIL ]"); Reset();
    printf("  %s\n", why);
}
static void StepWait(const char* what) {
    Col(C_WARN); printf("[ WAIT ]"); Reset();
    printf("  %s\n", what);
    fflush(stdout);
}
static void Info(const char* fmt, ...) {
    va_list ap; va_start(ap, fmt);
    Col(C_DIM); printf("        > "); Reset();
    vprintf(fmt, ap);
    printf("\n");
    va_end(ap);
}

static DWORD FindProc(const wchar_t* name) {
    HANDLE s = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
    if (s == INVALID_HANDLE_VALUE) return 0;
    PROCESSENTRY32W pe; pe.dwSize = sizeof(pe);
    DWORD pid = 0;
    if (Process32FirstW(s, &pe)) {
        do { if (!_wcsicmp(pe.szExeFile, name)) { pid = pe.th32ProcessID; break; } }
        while (Process32NextW(s, &pe));
    }
    CloseHandle(s);
    return pid;
}

static bool IsReady(void* va) {
    __try { return ((NaCtx*)va)->ready == NA_READY; }
    __except (EXCEPTION_EXECUTE_HANDLER) { return false; }
}

static bool ReadHandoff(NaHandoff* out) {
    HANDLE f = CreateFileW(kHandoffPath, GENERIC_READ,
                           FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                           NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (f == INVALID_HANDLE_VALUE) return false;
    DWORD rd = 0;
    BOOL ok = ReadFile(f, out, sizeof(*out), &rd, NULL);
    CloseHandle(f);
    return ok && rd == sizeof(*out);
}

static bool Send(ULONG cmd, DWORD pid, ULONGLONG addr, ULONG size, const void* in, void* out, DWORD timeoutMs = 5000) {
    if (!g_ctx) return false;
    g_ctx->pid = pid; g_ctx->cmd = cmd; g_ctx->addr = addr; g_ctx->size = size;
    if (in && size) memcpy(g_ctx->data, in, size);
    InterlockedIncrement(&g_ctx->seq);
    LONG t = g_ctx->seq;
    DWORD start = GetTickCount();
    while (g_ctx->seq_out != t) {
        Sleep(0);
        if (GetTickCount() - start > timeoutMs) return false;
    }
    if (g_ctx->status < 0) return false;
    if (out && size) memcpy(out, g_ctx->data, size);
    return true;
}

static bool NaRead(DWORD pid, ULONGLONG a, void* b, ULONG s) {
    return s <= NA_MAX_XFER && Send(NA_CMD_READ, pid, a, s, nullptr, b);
}
static bool NaBase(DWORD pid, ULONGLONG* out) {
    if (!Send(NA_CMD_BASE, pid, 0, 0, nullptr, nullptr)) return false;
    *out = *(ULONGLONG*)g_ctx->data;
    return true;
}
static bool NaMod(DWORD pid, const wchar_t* n, ULONGLONG* b, ULONG* s) {
    size_t len = wcslen(n);
    if (len >= NA_MAX_MOD) return false;
    memcpy(g_ctx->data, n, (len + 1) * sizeof(wchar_t));
    g_ctx->pid = pid; g_ctx->cmd = NA_CMD_MOD; g_ctx->addr = 0; g_ctx->size = 0;
    InterlockedIncrement(&g_ctx->seq);
    LONG t = g_ctx->seq;
    DWORD start = GetTickCount();
    while (g_ctx->seq_out != t) {
        Sleep(0);
        if (GetTickCount() - start > 5000) return false;
    }
    if (g_ctx->status < 0) return false;
    *b = g_ctx->addr; *s = g_ctx->size;
    return true;
}

static int run_main(void) {
    g_con = GetStdHandle(STD_OUTPUT_HANDLE);
    if (g_con != INVALID_HANDLE_VALUE && g_con != NULL) {
        DWORD mode = 0;
        if (GetConsoleMode(g_con, &mode))
            SetConsoleMode(g_con, ENABLE_VIRTUAL_TERMINAL_PROCESSING | ENABLE_PROCESSED_OUTPUT);
    }

    system("cls");

    /* \SystemRoot in the driver is the real Windows directory, not always C: */
    wchar_t win[MAX_PATH];
    UINT winLen = GetWindowsDirectoryW(win, MAX_PATH);
    if (winLen > 0 && winLen < MAX_PATH) {
        _snwprintf_s(kHandoffDir, MAX_PATH, _TRUNCATE, L"%ls\\Temp\\nvcache", win);
        _snwprintf_s(kHandoffPath, MAX_PATH, _TRUNCATE, L"%ls\\Temp\\nvcache\\a.dat", win);
    }

    PrintLine();
    Col(C_INFO); printf("  AIMS CLIENT v11 (handshake only)              \n"); Reset();
    Col(C_DIM); printf("  driver must already be mapped via kd2.exe     \n"); Reset();
    PrintLine();
    printf("\n");

    int step = 1, total = 5;

    StepBegin(step++, total, "Cleaning stale handoff");
    DeleteFileW(kHandoffPath);
    RemoveDirectoryW(kHandoffDir);
    if (!CreateDirectoryW(kHandoffDir, NULL) && GetLastError() != ERROR_ALREADY_EXISTS) {
        StepFail("cannot create handoff dir (run as admin)");
        return 1;
    }
    StepOK();

    StepBegin(step++, total, "Writing handoff file");
    NaHandoff h;
    RtlZeroMemory(&h, sizeof(h));
    h.Magic = NA_MAGIC;
    h.Key = (ULONG)(GetTickCount64() ^ (ULONGLONG)GetCurrentProcessId()) | 0x80000000;
    if (!h.Key) h.Key = 0xDEADBEEF;
    h.Pid = GetCurrentProcessId();
    h.StructSize = (ULONG)sizeof(NaCtx);
    h.UserVa = 0;
    h.State = 0;
    h.Status = 0;
    HANDLE f = CreateFileW(kHandoffPath, GENERIC_WRITE,
                           FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                           NULL, CREATE_ALWAYS,
                           FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM, NULL);
    if (f == INVALID_HANDLE_VALUE) {
        char b[80];
        snprintf(b, sizeof(b), "cannot write file (err %lu) - run as admin", GetLastError());
        StepFail(b);
        return 1;
    }
    DWORD w = 0;
    if (!WriteFile(f, &h, sizeof(h), &w, NULL) || w != sizeof(h)) {
        StepFail("cannot write handoff data");
        CloseHandle(f);
        return 1;
    }
    CloseHandle(f);
    StepOK();

    StepBegin(step++, total, "Waiting for driver to map mailbox");
    void* va = nullptr;
    ULONG failStatus = 0;
    DWORD start = GetTickCount();
    DWORD lastBeat = start;
    int dots = 0;
    while (GetTickCount() - start < 60000) {
        NaHandoff r;
        if (ReadHandoff(&r) && r.Magic == NA_MAGIC &&
            r.Key == h.Key && r.Pid == h.Pid &&
            r.StructSize == (ULONG)sizeof(NaCtx)) {
            if (r.State == NA_FAIL) { failStatus = r.Status; break; }
            if (r.State == NA_READY && r.UserVa) {
                va = (void*)(ULONG_PTR)r.UserVa;
                break;
            }
        }
        DWORD now = GetTickCount();
        if (now - lastBeat > 1000) {
            lastBeat = now;
            dots++;
            printf(".");
            fflush(stdout);
        }
        Sleep(50);
    }
    if (dots) printf("\n");
    if (failStatus) {
        StepFail("driver rejected handshake");
        Info("NTSTATUS 0x%08lX", failStatus);
        DeleteFileW(kHandoffPath);
        return 1;
    }
    if (!va) {
        StepFail("timeout after 60s");
        printf("[!] driver never reported a mailbox -> check kd2's DriverEntry status\n");
        return 1;
    }
    DeleteFileW(kHandoffPath);
    char detail[64];
    snprintf(detail, sizeof(detail), "mailbox at 0x%p", va);
    StepOK(detail);

    StepBegin(step++, total, "Waiting for mailbox ready");
    g_ctx = (NaCtx*)va;
    start = GetTickCount();
    while (GetTickCount() - start < 10000 && !IsReady(va))
        Sleep(10);
    if (!IsReady(va)) { StepFail("ready flag not set"); return 1; }
    StepOK();

    StepBegin(step++, total, "Waiting for robrun.exe to start");
    StepWait("launch the game now");
    DWORD gamePid = 0;
    start = GetTickCount();
    while (GetTickCount() - start < 120000) {
        gamePid = FindProc(L"robrun.exe");
        if (gamePid) break;
        Sleep(500);
    }
    if (!gamePid) { StepFail("robrun.exe not detected in 2 minutes"); return 1; }
    printf("\n");
    Info("game pid: %lu", gamePid);
    Sleep(3000);
    StepOK();

    printf("\n");
    PrintLine();
    Col(C_INFO); printf("  VERIFYING\n"); Reset();
    PrintLine();

    ULONGLONG base = 0;
    if (!NaBase(gamePid, &base)) { StepFail("base read failed"); return 1; }
    Info("game base: 0x%llX", base);

    UCHAR mz[2] = {0};
    if (!NaRead(gamePid, base, mz, 2)) { StepFail("read failed"); return 1; }
    if (mz[0] != 'M' || mz[1] != 'Z') { StepFail("bad MZ signature"); return 1; }
    Info("MZ OK");

    ULONGLONG ga = 0; ULONG gs = 0;
    if (NaMod(gamePid, L"GameAssembly.dll", &ga, &gs))
        Info("GameAssembly.dll: 0x%llX size 0x%X", ga, gs);
    else
        Info("GameAssembly.dll: not found yet (retry after in-game)");

    printf("\n");
    PrintLine();
    Col(C_OK); printf("  READY - driver active, aim/ESP can run    \n"); Reset();
    PrintLine();
    return 0;
}

int wmain(int, wchar_t**) {
    int rc = 99;
    __try { rc = run_main(); }
    __except (EXCEPTION_EXECUTE_HANDLER) {
        printf("\n[ CRASH: SEH 0x%08X ]\n", GetExceptionCode());
        rc = 99;
    }
    printf("\n[ exit code: %d ]\n", rc);
    printf("Press any key to close...\n");
    _getch();
    return rc;
}