// ============================================================================
//  denuvo-anti-cheat-api-stub.dll  -  no-op Denuvo Anti-Cheat integration stub
// ----------------------------------------------------------------------------
//  Warlander's servers shut down 2026-01-20; the title is delisted and has no
//  online play. Its exe integrates the Denuvo Anti-Cheat API and, at startup,
//  tries to load "denuvo-anti-cheat-api-stub.dll" from the game folder BEFORE
//  it falls back to extracting/installing the real kernel runtime (confirmed by
//  a boot trace: the api-stub load is attempted first and, only when it returns
//  STATUS_DLL_NOT_FOUND, the installer path runs). This is that stub: it exports
//  denuvo_ac_api_create() and hands back an object so the anti-cheat is treated
//  as present-but-inert and the offline, owner-run game launches without the
//  kernel driver ever installing.
//
//  Drop next to warlander.exe (the Steam install folder). Delete to restore.
//
//  denuvo_ac_api_create() returns a pointer the game treats as a table of
//  function pointers. We don't yet know the exact struct layout, so every slot
//  is a distinct logging thunk: each records WHICH slot the game called and the
//  caller return address into denuvo_stub.log. That trace lets us reconstruct
//  the real ABI (which slots are called, in what order) and refine return
//  values slot-by-slot if a plain 0 is not accepted.
// ============================================================================
#include <windows.h>
#include <intrin.h>
#include <cstdio>
#include <cstdarg>
#include <utility>

static const wchar_t *kLog = L"C:\\Users\\owner\\AppData\\Local\\Temp\\denuvo_stub.log";

static void slog(const char *fmt, ...)
{
    char buf[512];
    va_list ap; va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);
    if (n < 0) return;
    HANDLE h = CreateFileW(kLog, FILE_APPEND_DATA, FILE_SHARE_READ | FILE_SHARE_WRITE,
                           NULL, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    if (h != INVALID_HANDLE_VALUE) { DWORD w; WriteFile(h, buf, (DWORD)n, &w, NULL); CloseHandle(h); }
}

// A distinct logging thunk per table slot. Returns 0 (assumed success/NONE).
// Callable through any x64 function-pointer signature (extra args ignored).
template <int N>
static unsigned long long slot_fn(void)
{
    slog("[slot %3d] called  ret=%p\n", N, _ReturnAddress());
    return 0;
}

static void *g_api_table[256];

template <size_t... I>
static void fill_table(std::index_sequence<I...>)
{
    ((g_api_table[I] = (void *)&slot_fn<(int)I>), ...);
}

extern "C" __declspec(dllexport) void *denuvo_ac_api_create(void)
{
    static bool built = false;
    if (!built) { fill_table(std::make_index_sequence<256>{}); built = true; }
    slog("[create] denuvo_ac_api_create  ret=%p  -> table=%p\n", _ReturnAddress(), (void *)g_api_table);
    return g_api_table;
}

// ---------------------------------------------------------------------------
//  Runtime export surface the AC client polls for readiness. The dev stub must
//  mirror the real runtime's exports so the client's handshake resolves and
//  reports "ready" instead of timing out (class=waiting). Per the original
//  research patch: runtimeApiDriverHandshakeStatus  1=SUCCESS 0=FAILURE
//  anything-else=NOT_AVAILABLE - so we must return 1 there. The others return 1
//  as well (arm/ready/ok); each is logged so we can retune from real behaviour.
// ---------------------------------------------------------------------------
#define STUB_EXPORT(name, retval)                                              \
    extern "C" __declspec(dllexport) unsigned long long name(void)             \
    {                                                                          \
        slog("[api] " #name "  ret=%p  -> " #retval "\n", _ReturnAddress());   \
        return (retval);                                                       \
    }

STUB_EXPORT(runtimeApiDriverHandshakeStatus, 1)   // 1 = SUCCESS (readiness poll)
STUB_EXPORT(runtimeApiDriverHandshake,       1)
STUB_EXPORT(runtimeApiDriverHello,           1)
STUB_EXPORT(runtimeApiInit,                  1)
STUB_EXPORT(runtimeApiInit2,                 1)
STUB_EXPORT(runtimeApiServiceEntryPoint,     1)
STUB_EXPORT(stopServices,                    0)   // no-op teardown

BOOL WINAPI DllMain(HINSTANCE h, DWORD reason, LPVOID)
{
    if (reason == DLL_PROCESS_ATTACH) {
        DisableThreadLibraryCalls(h);
        slog("\n=== denuvo-anti-cheat-api-stub.dll loaded (PID %lu) ===\n", GetCurrentProcessId());
    }
    return TRUE;
}
