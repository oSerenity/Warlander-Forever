// ============================================================================
//  Warlander d3d12.dll proxy  -  network debug + PlayFab redirect + overlay
// ----------------------------------------------------------------------------
//  * Forwards every real d3d12 export to d3d12_real.dll (install.bat sets that
//    up by copying the genuine system d3d12.dll).
//  * IAT-hooks WinHTTP inside warlander.exe and rewrites every request aimed at
//    2377d.playfabapi.com so it goes to a local backend (plain HTTP).
//  * Renders an in-game ImGui log window ON TOP of the game via a D3D12
//    Present hook (kiero + MinHook), and optionally mirrors the log to a
//    console + warlander_proxy.log.
//
//  Everything is driven by proxy.ini next to the exe.
// ============================================================================

#include <windows.h>
#include <winhttp.h>
#include <winternl.h>
#include <winsvc.h>
#include <winreg.h>
#include <wintrust.h>
#include <softpub.h>
#include <shellapi.h>
#pragma comment(lib, "shell32.lib")

// Local ANSI_STRING layout (avoids depending on ntdef.h being pulled in).
struct AnsiStr { USHORT Length; USHORT MaximumLength; PCHAR Buffer; };
#include <d3d12.h>
#include <dxgi1_4.h>
#include <cstdio>
#include <cstdint>
#include <cstdarg>
#include <string>
#include <deque>
#include <mutex>

#include "minhook/include/MinHook.h"
#pragma comment(lib, "wintrust.lib")

#include "thirdparty/kiero/kiero.h"
#include "thirdparty/imgui/imgui.h"
#include "thirdparty/imgui/backends/imgui_impl_dx12.h"
#include "thirdparty/imgui/backends/imgui_impl_win32.h"

#pragma comment(lib, "winhttp.lib")
#pragma comment(lib, "d3d12.lib")
#pragma comment(lib, "dxgi.lib")

// ---- Export forwarders: every real d3d12 export -> d3d12_real.dll -----------
#pragma comment(linker, "/export:ord99=d3d12_real.#99,@99,NONAME")
#pragma comment(linker, "/export:SetAppCompatStringPointer=d3d12_real.SetAppCompatStringPointer,@100")
#pragma comment(linker, "/export:D3D12CreateDevice=d3d12_real.D3D12CreateDevice,@101")
#pragma comment(linker, "/export:D3D12GetDebugInterface=d3d12_real.D3D12GetDebugInterface,@102")
#pragma comment(linker, "/export:D3D12CoreCreateLayeredDevice=d3d12_real.D3D12CoreCreateLayeredDevice,@103")
#pragma comment(linker, "/export:D3D12CoreGetLayeredDeviceSize=d3d12_real.D3D12CoreGetLayeredDeviceSize,@104")
#pragma comment(linker, "/export:D3D12CoreRegisterLayers=d3d12_real.D3D12CoreRegisterLayers,@105")
#pragma comment(linker, "/export:D3D12CreateRootSignatureDeserializer=d3d12_real.D3D12CreateRootSignatureDeserializer,@106")
#pragma comment(linker, "/export:D3D12CreateVersionedRootSignatureDeserializer=d3d12_real.D3D12CreateVersionedRootSignatureDeserializer,@107")
#pragma comment(linker, "/export:D3D12DeviceRemovedExtendedData=d3d12_real.D3D12DeviceRemovedExtendedData,@108")
#pragma comment(linker, "/export:D3D12EnableExperimentalFeatures=d3d12_real.D3D12EnableExperimentalFeatures,@109")
#pragma comment(linker, "/export:D3D12GetInterface=d3d12_real.D3D12GetInterface,@110")
#pragma comment(linker, "/export:D3D12PIXEventsReplaceBlock=d3d12_real.D3D12PIXEventsReplaceBlock,@111")
#pragma comment(linker, "/export:D3D12PIXGetThreadInfo=d3d12_real.D3D12PIXGetThreadInfo,@112")
#pragma comment(linker, "/export:D3D12PIXNotifyWakeFromFenceSignal=d3d12_real.D3D12PIXNotifyWakeFromFenceSignal,@113")
#pragma comment(linker, "/export:D3D12PIXReportCounter=d3d12_real.D3D12PIXReportCounter,@114")
#pragma comment(linker, "/export:D3D12SerializeRootSignature=d3d12_real.D3D12SerializeRootSignature,@115")
#pragma comment(linker, "/export:D3D12SerializeVersionedRootSignature=d3d12_real.D3D12SerializeVersionedRootSignature,@116")
#pragma comment(linker, "/export:GetBehaviorValue=d3d12_real.GetBehaviorValue,@117")

// kiero D3D12 methods-table indices (see thirdparty/kiero/METHODSTABLE.txt)
#define IDX_EXECUTE_COMMAND_LISTS 54
#define IDX_PRESENT               140
#define IDX_RESIZE_BUFFERS        145

#define WINHTTP_FLAG_SECURE_VAL 0x00800000

// ============================================================================
//  Config
// ============================================================================
static wchar_t g_targetHost[128]   = L"2377d.playfabapi.com";
static wchar_t g_targetHost2[128]  = L"ac-survey.codefusion.technology";  // Denuvo AC survey
static wchar_t g_redirectHost[128] = L"127.0.0.1";
static int     g_redirectPort      = 8080;
static int     g_stripTls          = 1;
static int     g_logBodies         = 1;
static int     g_useConsole        = 1;   // mirror log to a console window
static int     g_useOverlay        = 1;   // draw the in-game ImGui overlay
static int     g_topmost           = 1;   // topmost console (when console on)
static int     g_traceBoot         = 0;   // inline-hook the loader/file/signature APIs
static int     g_spoofAc           = 0;   // fake "Denuvo AC service present" to skip the installer

// ============================================================================
//  Logging  (console + file + in-overlay ring buffer)
// ============================================================================
static FILE            *g_logFile = NULL;
static std::mutex       g_logMtx;
static std::deque<std::string> g_logRing;      // last N lines for the overlay
static const size_t     g_logRingMax = 500;
static volatile LONG    g_logDirty = 0;        // bumped whenever a line is added

static void log_line(const char *fmt, ...)
{
    char buf[4096];
    va_list ap; va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof(buf) - 2, fmt, ap);
    va_end(ap);
    if (n < 0) return;

    SYSTEMTIME st; GetLocalTime(&st);
    char stamp[32];
    snprintf(stamp, sizeof(stamp), "%02d:%02d:%02d.%03d ",
             st.wHour, st.wMinute, st.wSecond, st.wMilliseconds);

    std::string line = std::string(stamp) + buf;

    std::lock_guard<std::mutex> lock(g_logMtx);
    if (g_useConsole) { fputs(line.c_str(), stdout); fputc('\n', stdout); fflush(stdout); }
    if (g_logFile)    { fputs(line.c_str(), g_logFile); fputc('\n', g_logFile); fflush(g_logFile); }
    g_logRing.push_back(std::move(line));
    if (g_logRing.size() > g_logRingMax) g_logRing.pop_front();
    InterlockedIncrement(&g_logDirty);
}

// ============================================================================
//  proxy.ini loader
// ============================================================================
static void get_exe_dir(wchar_t *out, size_t cap)
{
    GetModuleFileNameW(NULL, out, (DWORD)cap);
    wchar_t *slash = wcsrchr(out, L'\\');
    if (slash) *(slash + 1) = 0;
}

static void load_config(void)
{
    wchar_t ini[MAX_PATH]; get_exe_dir(ini, MAX_PATH);
    wcscat_s(ini, MAX_PATH, L"proxy.ini");
    if (GetFileAttributesW(ini) == INVALID_FILE_ATTRIBUTES) return;

    GetPrivateProfileStringW(L"proxy", L"target_host",   g_targetHost,   g_targetHost,   128, ini);
    GetPrivateProfileStringW(L"proxy", L"target_host2",  g_targetHost2,  g_targetHost2,  128, ini);
    GetPrivateProfileStringW(L"proxy", L"redirect_host", g_redirectHost, g_redirectHost, 128, ini);
    g_redirectPort = GetPrivateProfileIntW(L"proxy", L"redirect_port", g_redirectPort, ini);
    g_stripTls     = GetPrivateProfileIntW(L"proxy", L"strip_tls",  g_stripTls,  ini);
    g_logBodies    = GetPrivateProfileIntW(L"proxy", L"log_bodies", g_logBodies, ini);
    g_useConsole   = GetPrivateProfileIntW(L"proxy", L"console",    g_useConsole, ini);
    g_useOverlay   = GetPrivateProfileIntW(L"proxy", L"overlay",    g_useOverlay, ini);
    g_topmost      = GetPrivateProfileIntW(L"proxy", L"topmost",    g_topmost,   ini);
    g_traceBoot    = GetPrivateProfileIntW(L"proxy", L"trace_boot", g_traceBoot, ini);
    g_spoofAc      = GetPrivateProfileIntW(L"proxy", L"spoof_ac",   g_spoofAc,   ini);
}

// ============================================================================
//  Redirected-handle tracking
// ============================================================================
#define MAX_HANDLES 256
static HINTERNET g_redirConn[MAX_HANDLES]; static int g_redirConnN;
static HINTERNET g_redirReq [MAX_HANDLES]; static int g_redirReqN;
static CRITICAL_SECTION g_setLock;

static void set_add(HINTERNET *arr, int *n, HINTERNET h)
{
    EnterCriticalSection(&g_setLock);
    if (*n < MAX_HANDLES) arr[(*n)++] = h;
    else { memmove(arr, arr + 1, (MAX_HANDLES - 1) * sizeof(HINTERNET)); arr[MAX_HANDLES - 1] = h; }
    LeaveCriticalSection(&g_setLock);
}
static int set_has(HINTERNET *arr, int n, HINTERNET h)
{
    EnterCriticalSection(&g_setLock);
    int found = 0;
    for (int i = 0; i < n; i++) if (arr[i] == h) { found = 1; break; }
    LeaveCriticalSection(&g_setLock);
    return found;
}

// ============================================================================
//  WinHTTP wrappers
// ============================================================================
typedef HINTERNET (WINAPI *WinHttpConnect_t)(HINTERNET, LPCWSTR, INTERNET_PORT, DWORD);
typedef HINTERNET (WINAPI *WinHttpOpenRequest_t)(HINTERNET, LPCWSTR, LPCWSTR, LPCWSTR, LPCWSTR, LPCWSTR*, DWORD);
typedef BOOL      (WINAPI *WinHttpSendRequest_t)(HINTERNET, LPCWSTR, DWORD, LPVOID, DWORD, DWORD, DWORD_PTR);

static WinHttpConnect_t     real_WinHttpConnect     = NULL;
static WinHttpOpenRequest_t real_WinHttpOpenRequest = NULL;
static WinHttpSendRequest_t real_WinHttpSendRequest = NULL;

static HINTERNET WINAPI my_WinHttpConnect(HINTERNET hSession, LPCWSTR pswzServerName,
                                          INTERNET_PORT nServerPort, DWORD dwReserved)
{
    if (pswzServerName && (_wcsicmp(pswzServerName, g_targetHost) == 0 ||
                           _wcsicmp(pswzServerName, g_targetHost2) == 0)) {
        log_line("[connect] %S:%u  ->  %S:%d", pswzServerName, nServerPort,
                 g_redirectHost, g_redirectPort);
        HINTERNET h = real_WinHttpConnect(hSession, g_redirectHost,
                                          (INTERNET_PORT)g_redirectPort, dwReserved);
        if (h) set_add(g_redirConn, &g_redirConnN, h);
        return h;
    }
    return real_WinHttpConnect(hSession, pswzServerName, nServerPort, dwReserved);
}

static HINTERNET WINAPI my_WinHttpOpenRequest(HINTERNET hConnect, LPCWSTR pwszVerb,
        LPCWSTR pwszObjectName, LPCWSTR pwszVersion, LPCWSTR pwszReferrer,
        LPCWSTR *ppwszAcceptTypes, DWORD dwFlags)
{
    int redirected = set_has(g_redirConn, g_redirConnN, hConnect);
    if (redirected && g_stripTls) dwFlags &= ~WINHTTP_FLAG_SECURE_VAL;

    HINTERNET h = real_WinHttpOpenRequest(hConnect, pwszVerb, pwszObjectName,
                                          pwszVersion, pwszReferrer, ppwszAcceptTypes, dwFlags);
    if (redirected) {
        log_line("[request] %S %S", pwszVerb ? pwszVerb : L"GET",
                 pwszObjectName ? pwszObjectName : L"/");
        if (h) set_add(g_redirReq, &g_redirReqN, h);
    }
    return h;
}

static BOOL WINAPI my_WinHttpSendRequest(HINTERNET hRequest, LPCWSTR lpszHeaders,
        DWORD dwHeadersLength, LPVOID lpOptional, DWORD dwOptionalLength,
        DWORD dwTotalLength, DWORD_PTR dwContext)
{
    if (g_logBodies && lpOptional && dwOptionalLength &&
        set_has(g_redirReq, g_redirReqN, hRequest)) {
        DWORD n = dwOptionalLength; if (n > 2000) n = 2000;
        log_line("[body]    %.*s%s", (int)n, (const char*)lpOptional,
                 dwOptionalLength > 2000 ? " ...(truncated)" : "");
    }
    return real_WinHttpSendRequest(hRequest, lpszHeaders, dwHeadersLength,
                                   lpOptional, dwOptionalLength, dwTotalLength, dwContext);
}

// ============================================================================
//  IAT hooking
// ============================================================================
static void *iat_hook(HMODULE mod, const char *dllName, const char *funcName,
                      void *expected, void *replacement)
{
    BYTE *base = (BYTE*)mod;
    IMAGE_DOS_HEADER *dos = (IMAGE_DOS_HEADER*)base;
    IMAGE_NT_HEADERS *nt  = (IMAGE_NT_HEADERS*)(base + dos->e_lfanew);
    IMAGE_DATA_DIRECTORY imp = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
    if (!imp.VirtualAddress) return NULL;

    IMAGE_IMPORT_DESCRIPTOR *desc = (IMAGE_IMPORT_DESCRIPTOR*)(base + imp.VirtualAddress);
    for (; desc->Name; desc++) {
        const char *name = (const char*)(base + desc->Name);
        if (_stricmp(name, dllName) != 0) continue;

        IMAGE_THUNK_DATA *oft = desc->OriginalFirstThunk
                              ? (IMAGE_THUNK_DATA*)(base + desc->OriginalFirstThunk) : NULL;
        IMAGE_THUNK_DATA *ft  = (IMAGE_THUNK_DATA*)(base + desc->FirstThunk);
        for (; ft->u1.Function; ft++, (void)(oft && ++oft)) {
            int match = 0;
            if (oft && !(oft->u1.Ordinal & IMAGE_ORDINAL_FLAG)) {
                const char *fname =
                    (const char*)((IMAGE_IMPORT_BY_NAME*)(base + oft->u1.AddressOfData))->Name;
                match = (_stricmp(fname, funcName) == 0);
            } else if (expected) {
                match = ((void*)ft->u1.Function == expected);
            }
            if (!match) continue;

            DWORD old;
            void *original = (void*)ft->u1.Function;
            VirtualProtect(&ft->u1.Function, sizeof(void*), PAGE_READWRITE, &old);
            ft->u1.Function = (ULONGLONG)replacement;
            VirtualProtect(&ft->u1.Function, sizeof(void*), old, &old);
            return original;
        }
    }
    return NULL;
}

// ============================================================================
//  Console
// ============================================================================
static void open_console(void)
{
    if (!g_useConsole) return;
    AllocConsole();
    SetConsoleOutputCP(CP_UTF8);
    SetConsoleTitleW(L"Warlander Proxy  -  network log");
    FILE *dummy;
    freopen_s(&dummy, "CONOUT$", "w", stdout);
    freopen_s(&dummy, "CONOUT$", "w", stderr);
    if (g_topmost) {
        HWND hc = GetConsoleWindow();
        if (hc) SetWindowPos(hc, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE);
    }
}

// ============================================================================
//  D3D12 overlay
// ============================================================================
extern IMGUI_IMPL_API LRESULT ImGui_ImplWin32_WndProcHandler(HWND, UINT, WPARAM, LPARAM);

struct FrameCtx {
    ID3D12CommandAllocator     *alloc  = nullptr;
    ID3D12Resource             *rt     = nullptr;
    D3D12_CPU_DESCRIPTOR_HANDLE rtvHandle{};
};

// Simple descriptor-heap allocator for the ImGui SRV heap (font + any textures).
struct SrvHeapAlloc {
    ID3D12DescriptorHeap       *heap = nullptr;
    D3D12_CPU_DESCRIPTOR_HANDLE cpu0{};
    D3D12_GPU_DESCRIPTOR_HANDLE gpu0{};
    UINT                        inc = 0;
    ImVector<int>               freeIdx;
    void Create(ID3D12Device *dev, ID3D12DescriptorHeap *h) {
        heap = h;
        D3D12_DESCRIPTOR_HEAP_DESC d = h->GetDesc();
        cpu0 = h->GetCPUDescriptorHandleForHeapStart();
        gpu0 = h->GetGPUDescriptorHandleForHeapStart();
        inc  = dev->GetDescriptorHandleIncrementSize(d.Type);
        freeIdx.reserve((int)d.NumDescriptors);
        for (int n = (int)d.NumDescriptors; n > 0; n--) freeIdx.push_back(n - 1);
    }
    void Alloc(D3D12_CPU_DESCRIPTOR_HANDLE *oc, D3D12_GPU_DESCRIPTOR_HANDLE *og) {
        int i = freeIdx.back(); freeIdx.pop_back();
        oc->ptr = cpu0.ptr + (SIZE_T)i * inc;
        og->ptr = gpu0.ptr + (UINT64)i * inc;
    }
    void Free(D3D12_CPU_DESCRIPTOR_HANDLE oc, D3D12_GPU_DESCRIPTOR_HANDLE) {
        int i = (int)((oc.ptr - cpu0.ptr) / inc);
        freeIdx.push_back(i);
    }
};

static ID3D12Device          *g_device        = nullptr;
static ID3D12CommandQueue    *g_cmdQueue      = nullptr;   // captured from the game
static ID3D12GraphicsCommandList *g_cmdList   = nullptr;
static ID3D12DescriptorHeap  *g_rtvHeap       = nullptr;
static ID3D12DescriptorHeap  *g_srvHeap       = nullptr;
static SrvHeapAlloc           g_srvAlloc;
static FrameCtx              *g_frames         = nullptr;
static UINT                   g_frameCount     = 0;
static HWND                   g_hwnd           = nullptr;
static bool                   g_imguiInit      = false;   // ImGui context + backends
static bool                   g_rtvInit        = false;   // our RTVs / allocators
static WNDPROC                g_origWndProc    = nullptr;
static bool                   g_showOverlay    = true;

typedef HRESULT (WINAPI *Present_t)(IDXGISwapChain3*, UINT, UINT);
typedef void    (WINAPI *ExecCmd_t)(ID3D12CommandQueue*, UINT, ID3D12CommandList* const*);
typedef HRESULT (WINAPI *Resize_t)(IDXGISwapChain3*, UINT, UINT, UINT, DXGI_FORMAT, UINT);
static Present_t oPresent = nullptr;
static ExecCmd_t oExec    = nullptr;
static Resize_t  oResize  = nullptr;

static void srv_alloc_cb(ImGui_ImplDX12_InitInfo*, D3D12_CPU_DESCRIPTOR_HANDLE *c, D3D12_GPU_DESCRIPTOR_HANDLE *g) { g_srvAlloc.Alloc(c, g); }
static void srv_free_cb (ImGui_ImplDX12_InitInfo*, D3D12_CPU_DESCRIPTOR_HANDLE c,  D3D12_GPU_DESCRIPTOR_HANDLE g)  { g_srvAlloc.Free(c, g); }

static LRESULT CALLBACK hkWndProc(HWND hWnd, UINT msg, WPARAM w, LPARAM l)
{
    if (g_showOverlay)
        ImGui_ImplWin32_WndProcHandler(hWnd, msg, w, l);
    return CallWindowProcW(g_origWndProc, hWnd, msg, w, l);
}

static void cleanup_rtvs(void)
{
    if (g_cmdList) { g_cmdList->Release(); g_cmdList = nullptr; }
    if (g_frames) {
        for (UINT i = 0; i < g_frameCount; i++) {
            if (g_frames[i].rt)    g_frames[i].rt->Release();
            if (g_frames[i].alloc) g_frames[i].alloc->Release();
        }
        delete[] g_frames; g_frames = nullptr;
    }
    if (g_rtvHeap) { g_rtvHeap->Release(); g_rtvHeap = nullptr; }
    g_rtvInit = false;
}

static bool build_rtvs(IDXGISwapChain3 *sc)
{
    DXGI_SWAP_CHAIN_DESC sd; sc->GetDesc(&sd);
    g_frameCount = sd.BufferCount;
    g_hwnd       = sd.OutputWindow;

    D3D12_DESCRIPTOR_HEAP_DESC rtv{};
    rtv.Type = D3D12_DESCRIPTOR_HEAP_TYPE_RTV;
    rtv.NumDescriptors = g_frameCount;
    rtv.Flags = D3D12_DESCRIPTOR_HEAP_FLAG_NONE;
    if (FAILED(g_device->CreateDescriptorHeap(&rtv, IID_PPV_ARGS(&g_rtvHeap)))) return false;

    UINT rtvInc = g_device->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_RTV);
    D3D12_CPU_DESCRIPTOR_HANDLE h = g_rtvHeap->GetCPUDescriptorHandleForHeapStart();

    g_frames = new FrameCtx[g_frameCount];
    for (UINT i = 0; i < g_frameCount; i++) {
        g_frames[i].rtvHandle = h;
        if (FAILED(sc->GetBuffer(i, IID_PPV_ARGS(&g_frames[i].rt)))) return false;
        g_device->CreateRenderTargetView(g_frames[i].rt, nullptr, h);
        if (FAILED(g_device->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT,
                   IID_PPV_ARGS(&g_frames[i].alloc)))) return false;
        h.ptr += rtvInc;
    }
    if (FAILED(g_device->CreateCommandList(0, D3D12_COMMAND_LIST_TYPE_DIRECT,
               g_frames[0].alloc, nullptr, IID_PPV_ARGS(&g_cmdList)))) return false;
    g_cmdList->Close();
    g_rtvInit = true;
    return true;
}

static bool init_imgui(IDXGISwapChain3 *sc)
{
    if (FAILED(sc->GetDevice(IID_PPV_ARGS(&g_device)))) return false;
    DXGI_SWAP_CHAIN_DESC sd; sc->GetDesc(&sd);

    D3D12_DESCRIPTOR_HEAP_DESC srv{};
    srv.Type = D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV;
    srv.NumDescriptors = 64;
    srv.Flags = D3D12_DESCRIPTOR_HEAP_FLAG_SHADER_VISIBLE;
    if (FAILED(g_device->CreateDescriptorHeap(&srv, IID_PPV_ARGS(&g_srvHeap)))) return false;
    g_srvAlloc.Create(g_device, g_srvHeap);

    ImGui::CreateContext();
    ImGui::GetIO().IniFilename = nullptr;
    ImGui::StyleColorsDark();

    if (!ImGui_ImplWin32_Init(sd.OutputWindow)) return false;

    ImGui_ImplDX12_InitInfo info{};
    info.Device               = g_device;
    info.CommandQueue         = g_cmdQueue;
    info.NumFramesInFlight    = (int)sd.BufferCount;
    info.RTVFormat            = sd.BufferDesc.Format;
    info.SrvDescriptorHeap    = g_srvHeap;
    info.SrvDescriptorAllocFn = srv_alloc_cb;
    info.SrvDescriptorFreeFn  = srv_free_cb;
    if (!ImGui_ImplDX12_Init(&info)) return false;

    // Route input to ImGui by subclassing the game window.
    g_origWndProc = (WNDPROC)SetWindowLongPtrW(sd.OutputWindow, GWLP_WNDPROC, (LONG_PTR)hkWndProc);

    g_imguiInit = true;
    log_line("[overlay] ImGui D3D12 initialised (%ux%u, %u buffers). Press INSERT to toggle.",
             sd.BufferDesc.Width, sd.BufferDesc.Height, sd.BufferCount);
    return true;
}

static void draw_overlay(void)
{
    if (GetAsyncKeyState(VK_INSERT) & 1) g_showOverlay = !g_showOverlay;
    if (!g_showOverlay) return;

    ImGui::SetNextWindowSize(ImVec2(760, 420), ImGuiCond_FirstUseEver);
    ImGui::SetNextWindowBgAlpha(0.85f);
    if (ImGui::Begin("Warlander Proxy  -  network log  (INSERT to hide)")) {
        ImGui::Text("capture %S  ->  %S:%d   strip_tls=%d",
                    g_targetHost, g_redirectHost, g_redirectPort, g_stripTls);
        ImGui::Separator();
        ImGui::BeginChild("log", ImVec2(0, 0), false, ImGuiWindowFlags_HorizontalScrollbar);
        {
            std::lock_guard<std::mutex> lock(g_logMtx);
            for (const std::string &s : g_logRing)
                ImGui::TextUnformatted(s.c_str());
        }
        if (GetAsyncKeyState(VK_END) & 1) {}       // reserved
        if (ImGui::GetScrollY() >= ImGui::GetScrollMaxY() - 4.0f)
            ImGui::SetScrollHereY(1.0f);           // autoscroll when at bottom
        ImGui::EndChild();
    }
    ImGui::End();
}

static HRESULT WINAPI hkPresent(IDXGISwapChain3 *sc, UINT sync, UINT flags)
{
    if (!g_cmdQueue) return oPresent(sc, sync, flags);          // wait for the queue
    if (!g_imguiInit && !init_imgui(sc)) return oPresent(sc, sync, flags);
    if (!g_rtvInit   && !build_rtvs(sc)) return oPresent(sc, sync, flags);

    ImGui_ImplDX12_NewFrame();
    ImGui_ImplWin32_NewFrame();
    ImGui::NewFrame();
    draw_overlay();
    ImGui::Render();

    UINT idx = sc->GetCurrentBackBufferIndex();
    if (idx >= g_frameCount) { oPresent(sc, sync, flags); return S_OK; }
    FrameCtx &fc = g_frames[idx];

    fc.alloc->Reset();
    D3D12_RESOURCE_BARRIER b{};
    b.Type  = D3D12_RESOURCE_BARRIER_TYPE_TRANSITION;
    b.Flags = D3D12_RESOURCE_BARRIER_FLAG_NONE;
    b.Transition.pResource   = fc.rt;
    b.Transition.Subresource = D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES;
    b.Transition.StateBefore = D3D12_RESOURCE_STATE_PRESENT;
    b.Transition.StateAfter  = D3D12_RESOURCE_STATE_RENDER_TARGET;

    g_cmdList->Reset(fc.alloc, nullptr);
    g_cmdList->ResourceBarrier(1, &b);
    g_cmdList->OMSetRenderTargets(1, &fc.rtvHandle, FALSE, nullptr);
    g_cmdList->SetDescriptorHeaps(1, &g_srvHeap);
    ImGui_ImplDX12_RenderDrawData(ImGui::GetDrawData(), g_cmdList);
    b.Transition.StateBefore = D3D12_RESOURCE_STATE_RENDER_TARGET;
    b.Transition.StateAfter  = D3D12_RESOURCE_STATE_PRESENT;
    g_cmdList->ResourceBarrier(1, &b);
    g_cmdList->Close();

    ID3D12CommandList *lists[] = { g_cmdList };
    g_cmdQueue->ExecuteCommandLists(1, lists);

    return oPresent(sc, sync, flags);
}

static void WINAPI hkExec(ID3D12CommandQueue *q, UINT n, ID3D12CommandList* const* l)
{
    if (!g_cmdQueue && q && q->GetDesc().Type == D3D12_COMMAND_LIST_TYPE_DIRECT)
        g_cmdQueue = q;
    oExec(q, n, l);
}

static HRESULT WINAPI hkResize(IDXGISwapChain3 *sc, UINT bufc, UINT w, UINT h,
                               DXGI_FORMAT fmt, UINT flags)
{
    cleanup_rtvs();                                // release back-buffer refs first
    return oResize(sc, bufc, w, h, fmt, flags);    // Present will rebuild our RTVs
}

static void init_overlay(void)
{
    if (!g_useOverlay) return;
    if (kiero::init(kiero::RenderType::D3D12) != kiero::Status::Success) {
        log_line("[overlay] kiero init failed - overlay disabled (console log still active).");
        return;
    }
    kiero::bind(IDX_PRESENT,               (void**)&oPresent, (void*)hkPresent);
    kiero::bind(IDX_EXECUTE_COMMAND_LISTS, (void**)&oExec,    (void*)hkExec);
    kiero::bind(IDX_RESIZE_BUFFERS,        (void**)&oResize,  (void*)hkResize);
    log_line("[overlay] D3D12 Present/ExecuteCommandLists/ResizeBuffers hooked.");
}

// ============================================================================
//  Boot trace  -  observe how the Denuvo AC client probes for its runtime
// ----------------------------------------------------------------------------
//  The AC integration is compiled inside warlander.exe behind Denuvo's DRM VM,
//  which resolves its own imports - so IAT hooks miss it. We inline-hook the
//  lowest-level OS entry points it must ultimately call:
//    LdrLoadDll     - what DLL it tries to load, from where, and success/fail
//    NtCreateFile   - raw file probes (runtime search paths, signature catalogs)
//    CreateFileW    - the readable form of the same, plus the installer drop
//    WinVerifyTrust - whether it signature-checks a component, and the verdict
//    CreateProcessW - whether it launches "Denuvo Anti-Cheat Installer.exe"
//  Only denuvo/anti-cheat/catalog-related paths are logged, to keep it focused.
//  Enable with  trace_boot = 1  in proxy.ini.  Note: if Denuvo issues direct
//  syscalls it can bypass the ntdll stubs; LdrLoadDll is the hardest to evade.
// ============================================================================
static bool wstr_has_i(const wchar_t *hay, const wchar_t *needle)
{
    if (!hay) return false;
    size_t nl = wcslen(needle);
    for (const wchar_t *p = hay; *p; ++p)
        if (_wcsnicmp(p, needle, nl) == 0) return true;
    return false;
}
// Any path we consider worth logging (runtime, stub, installer, signature data).
static bool trace_interesting(const wchar_t *s)
{
    return wstr_has_i(s, L"denuvo") || wstr_has_i(s, L"anti-cheat") ||
           wstr_has_i(s, L"api-stub") || wstr_has_i(s, L".cat") ||
           wstr_has_i(s, L"catroot");
}

// ---- path redirection: the (never-installed) Denuvo AC dir -> our copy -------
static const wchar_t *AC_MARK      = L"\\Denuvo Anti-Cheat\\";
static const wchar_t *AC_REDIR     = L"\\??\\C:\\Users\\owner\\Documents\\PC\\warlander\\ac_fake\\";
static const wchar_t *AC_REDIR_W32 = L"C:\\Users\\owner\\Documents\\PC\\warlander\\ac_fake\\";

static const wchar_t *wstrstr_i(const wchar_t *hay, int hayLen, const wchar_t *needle)
{
    int nl = (int)wcslen(needle);
    for (int i = 0; i + nl <= hayLen; i++)
        if (_wcsnicmp(hay + i, needle, nl) == 0) return hay + i;
    return NULL;
}

// If buf contains "\Denuvo Anti-Cheat\", rewrite into out as our ac_fake path.
// Returns length in wchars, or 0 if not applicable / doesn't fit.
static int build_redirect(const wchar_t *buf, int len, wchar_t *out, int outCap)
{
    const wchar_t *m = wstrstr_i(buf, len, AC_MARK);
    if (!m) return 0;
    const wchar_t *tail = m + wcslen(AC_MARK);
    int tailLen = (int)(len - (int)(tail - buf));
    int pfx = (int)wcslen(AC_REDIR);
    if (pfx + tailLen + 1 >= outCap) return 0;
    wmemcpy(out, AC_REDIR, pfx);
    wmemcpy(out + pfx, tail, tailLen);
    out[pfx + tailLen] = 0;
    return pfx + tailLen;
}

typedef NTSTATUS (NTAPI *LdrLoadDll_t)(PWSTR, PULONG, PUNICODE_STRING, PVOID*);
typedef NTSTATUS (NTAPI *NtCreateFile_t)(PHANDLE, ACCESS_MASK, POBJECT_ATTRIBUTES,
                    PIO_STATUS_BLOCK, PLARGE_INTEGER, ULONG, ULONG, ULONG, ULONG, PVOID, ULONG);
typedef HANDLE   (WINAPI *CreateFileW_t)(LPCWSTR, DWORD, DWORD, LPSECURITY_ATTRIBUTES,
                    DWORD, DWORD, HANDLE);
typedef BOOL     (WINAPI *CreateProcessW_t)(LPCWSTR, LPWSTR, LPSECURITY_ATTRIBUTES,
                    LPSECURITY_ATTRIBUTES, BOOL, DWORD, LPVOID, LPCWSTR,
                    LPSTARTUPINFOW, LPPROCESS_INFORMATION);
typedef LONG     (WINAPI *WinVerifyTrust_t)(HWND, GUID*, LPVOID);
typedef SC_HANDLE(WINAPI *OpenSCManagerW_t)(LPCWSTR, LPCWSTR, DWORD);
typedef SC_HANDLE(WINAPI *OpenServiceW_t)(SC_HANDLE, LPCWSTR, DWORD);
typedef BOOL     (WINAPI *QueryServiceStatusEx_t)(SC_HANDLE, SC_STATUS_TYPE, LPBYTE, DWORD, LPDWORD);
typedef LSTATUS  (APIENTRY *RegOpenKeyExW_t)(HKEY, LPCWSTR, DWORD, REGSAM, PHKEY);
typedef NTSTATUS (NTAPI *LdrGetProcedureAddress_t)(PVOID, AnsiStr*, ULONG, PVOID*);

static LdrLoadDll_t      real_LdrLoadDll      = NULL;
static NtCreateFile_t    real_NtCreateFile    = NULL;
static CreateFileW_t     real_CreateFileW     = NULL;
static CreateProcessW_t  real_CreateProcessW  = NULL;
static WinVerifyTrust_t  real_WinVerifyTrust  = NULL;
static OpenSCManagerW_t      real_OpenSCManagerW      = NULL;
static OpenServiceW_t        real_OpenServiceW        = NULL;
static QueryServiceStatusEx_t real_QueryServiceStatusEx = NULL;
static RegOpenKeyExW_t       real_RegOpenKeyExW       = NULL;
static LdrGetProcedureAddress_t real_LdrGetProcedureAddress = NULL;

// Track the base handles of AC DLLs so we can log every export the client
// resolves from them (the launcher / runtime contract we must reimplement).
static PVOID g_acMods[32]; static volatile LONG g_acModN = 0;
static bool ac_mod_known(PVOID b){ for (LONG i=0;i<g_acModN;i++) if (g_acMods[i]==b) return true; return false; }
static void ac_mod_add(PVOID b){ if (b && !ac_mod_known(b)) { LONG i=InterlockedIncrement(&g_acModN)-1; if (i<32) g_acMods[i]=b; } }

static NTSTATUS NTAPI hk_LdrLoadDll(PWSTR path, PULONG flags, PUNICODE_STRING name, PVOID *hOut)
{
    // Redirect a "\Denuvo Anti-Cheat\..." module load to our ac_fake copy (the
    // VM's loader bypasses our NtCreateFile/NtOpenFile hooks, but reaches here).
    if (g_spoofAc && name && name->Buffer) {
        int len = name->Length / 2;
        const wchar_t *m = wstrstr_i(name->Buffer, len, AC_MARK);
        if (m) {
            const wchar_t *tail = m + wcslen(AC_MARK);
            int tailLen = len - (int)(tail - name->Buffer);
            int pfx = (int)wcslen(AC_REDIR_W32);
            static wchar_t nb[1024];
            if (pfx + tailLen + 1 < 1024) {
                wmemcpy(nb, AC_REDIR_W32, pfx);
                wmemcpy(nb + pfx, tail, tailLen);
                nb[pfx + tailLen] = 0;
                UNICODE_STRING us2; us2.Buffer = nb;
                us2.Length = (USHORT)((pfx + tailLen) * 2); us2.MaximumLength = us2.Length + 2;
                NTSTATUS st = real_LdrLoadDll(path, flags, &us2, hOut);
                log_line("[Redirect LdrLoad] -> '%S'  status=0x%08lX  handle=%p", nb,
                         (unsigned long)st, hOut ? *hOut : NULL);
                if (st == 0 && hOut && *hOut) ac_mod_add(*hOut);
                return st;
            }
        }
    }
    NTSTATUS st = real_LdrLoadDll(path, flags, name, hOut);
    if (name && name->Buffer && trace_interesting(name->Buffer)) {
        PVOID h = hOut ? *hOut : NULL;
        log_line("[LdrLoadDll]   '%.*S'  ->  status=0x%08lX  handle=%p",
                 name->Length / 2, name->Buffer, (unsigned long)st, h);
        if (st == 0 && h) ac_mod_add(h);   // remember AC module base for export logging
    }
    return st;
}

static NTSTATUS NTAPI hk_NtCreateFile(PHANDLE h, ACCESS_MASK acc, POBJECT_ATTRIBUTES oa,
        PIO_STATUS_BLOCK iosb, PLARGE_INTEGER asz, ULONG fa, ULONG sh, ULONG cd,
        ULONG co, PVOID eab, ULONG eal)
{
    if (g_spoofAc && oa && oa->ObjectName && oa->ObjectName->Buffer) {
        wchar_t nb[1024];
        int nl = build_redirect(oa->ObjectName->Buffer, oa->ObjectName->Length / 2, nb, 1024);
        if (nl > 0) {
            UNICODE_STRING us2; us2.Buffer = nb; us2.Length = (USHORT)(nl * 2); us2.MaximumLength = (USHORT)(nl * 2);
            OBJECT_ATTRIBUTES oa2 = *oa; oa2.ObjectName = &us2;
            NTSTATUS st = real_NtCreateFile(h, acc, &oa2, iosb, asz, fa, sh, cd, co, eab, eal);
            log_line("[Redirect NtCreate] -> '%.*S'  status=0x%08lX", nl, nb, (unsigned long)st);
            return st;
        }
    }
    NTSTATUS st = real_NtCreateFile(h, acc, oa, iosb, asz, fa, sh, cd, co, eab, eal);
    if (oa && oa->ObjectName && oa->ObjectName->Buffer && trace_interesting(oa->ObjectName->Buffer))
        log_line("[NtCreateFile] '%.*S'  ->  status=0x%08lX",
                 oa->ObjectName->Length / 2, oa->ObjectName->Buffer, (unsigned long)st);
    return st;
}

typedef NTSTATUS (NTAPI *NtOpenFile_t)(PHANDLE, ACCESS_MASK, POBJECT_ATTRIBUTES, PIO_STATUS_BLOCK, ULONG, ULONG);
static NtOpenFile_t real_NtOpenFile = NULL;
static NTSTATUS NTAPI hk_NtOpenFile(PHANDLE h, ACCESS_MASK acc, POBJECT_ATTRIBUTES oa,
        PIO_STATUS_BLOCK iosb, ULONG sh, ULONG oo)
{
    if (g_spoofAc && oa && oa->ObjectName && oa->ObjectName->Buffer) {
        wchar_t nb[1024];
        int nl = build_redirect(oa->ObjectName->Buffer, oa->ObjectName->Length / 2, nb, 1024);
        if (nl > 0) {
            UNICODE_STRING us2; us2.Buffer = nb; us2.Length = (USHORT)(nl * 2); us2.MaximumLength = (USHORT)(nl * 2);
            OBJECT_ATTRIBUTES oa2 = *oa; oa2.ObjectName = &us2;
            NTSTATUS st = real_NtOpenFile(h, acc, &oa2, iosb, sh, oo);
            log_line("[Redirect NtOpen]  -> '%.*S'  status=0x%08lX", nl, nb, (unsigned long)st);
            return st;
        }
    }
    return real_NtOpenFile(h, acc, oa, iosb, sh, oo);
}

static HANDLE WINAPI hk_CreateFileW(LPCWSTR name, DWORD acc, DWORD share,
        LPSECURITY_ATTRIBUTES sa, DWORD disp, DWORD flags, HANDLE tmpl)
{
    HANDLE h = real_CreateFileW(name, acc, share, sa, disp, flags, tmpl);
    if (name && trace_interesting(name)) {
        DWORD err = (h == INVALID_HANDLE_VALUE) ? GetLastError() : 0;
        log_line("[CreateFileW]  '%S'  ->  %s (err=%lu)",
                 name, h == INVALID_HANDLE_VALUE ? "FAIL" : "ok", err);
    }
    return h;
}

static bool is_installer(const wchar_t *s) { return s && wstr_has_i(s, L"Denuvo Anti-Cheat Installer"); }

static BOOL WINAPI hk_CreateProcessW(LPCWSTR app, LPWSTR cmd, LPSECURITY_ATTRIBUTES pa,
        LPSECURITY_ATTRIBUTES ta, BOOL inh, DWORD cf, LPVOID env, LPCWSTR cwd,
        LPSTARTUPINFOW si, LPPROCESS_INFORMATION pi)
{
    if ((app && trace_interesting(app)) || (cmd && trace_interesting(cmd)))
        log_line("[CreateProcess] app='%S' cmd='%S'", app ? app : L"", cmd ? cmd : L"");
    if (g_spoofAc && (is_installer(app) || is_installer(cmd) ||
                      (app && wstr_has_i(app, L"crash-report")) ||
                      (cmd && wstr_has_i(cmd, L"crash-report")))) {
        log_line("[CreateProcess] AC helper intercepted -> cmd /c exit 0");
        wchar_t fake[] = L"cmd.exe /c exit 0";
        return real_CreateProcessW(NULL, fake, pa, ta, inh, cf, env, cwd, si, pi);
    }
    return real_CreateProcessW(app, cmd, pa, ta, inh, cf, env, cwd, si, pi);
}

typedef BOOL (WINAPI *ShellExecuteExW_t)(SHELLEXECUTEINFOW*);
static ShellExecuteExW_t real_ShellExecuteExW = NULL;
static BOOL WINAPI hk_ShellExecuteExW(SHELLEXECUTEINFOW *si)
{
    if (g_spoofAc && si && (is_installer(si->lpFile) || is_installer(si->lpParameters))) {
        log_line("[ShellExec]   INSTALLER intercepted -> fake success (no elevation, no install)");
        SHELLEXECUTEINFOW s2 = *si;
        s2.lpVerb = NULL;                 // drop "runas" -> no UAC
        s2.lpFile = L"cmd.exe";
        static wchar_t params[] = L"/c exit 0";
        s2.lpParameters = params;
        s2.lpDirectory = NULL;
        s2.fMask |= SEE_MASK_NOCLOSEPROCESS;
        BOOL r = real_ShellExecuteExW(&s2);
        si->hProcess = s2.hProcess;       // hand the launcher a handle that exits 0
        si->hInstApp = s2.hInstApp;
        return r;
    }
    return real_ShellExecuteExW(si);
}

static LONG WINAPI hk_WinVerifyTrust(HWND hwnd, GUID *action, LPVOID data)
{
    LONG r = real_WinVerifyTrust(hwnd, action, data);
    const wchar_t *file = L"(?)";
    if (data) {
        WINTRUST_DATA *wd = (WINTRUST_DATA*)data;
        if (wd->dwUnionChoice == WTD_CHOICE_FILE && wd->pFile && wd->pFile->pcwszFilePath)
            file = wd->pFile->pcwszFilePath;
        else if (wd->dwUnionChoice == WTD_CHOICE_CATALOG && wd->pCatalog &&
                 wd->pCatalog->pcwszMemberFilePath)
            file = wd->pCatalog->pcwszMemberFilePath;
    }
    log_line("[WinVerifyTrust] '%S'  ->  0x%08lX %s",
             file, (unsigned long)r, r == 0 ? "(TRUSTED)" : "(not trusted)");
    return r;
}

// --- AC install-decision gate: service + registry + export resolution -------
// Sentinel handle we hand back for a spoofed "Denuvo Anti-Cheat" service so the
// client believes it is installed & running and skips launching the installer.
#define FAKE_SVC ((SC_HANDLE)(ULONG_PTR)0xDAC0FFEE)
typedef BOOL (WINAPI *CloseServiceHandle_t)(SC_HANDLE);
static CloseServiceHandle_t real_CloseServiceHandle = NULL;
static volatile LONG g_acDone = 0;   // set once the fake update exchange completes

static SC_HANDLE WINAPI hk_OpenServiceW(SC_HANDLE scm, LPCWSTR svc, DWORD acc)
{
    if (g_spoofAc && svc && wstr_has_i(svc, L"Denuvo Anti-Cheat")) {
        log_line("[OpenService]  '%S'  ->  SPOOFED present (fake handle)", svc);
        return FAKE_SVC;
    }
    SC_HANDLE h = real_OpenServiceW(scm, svc, acc);
    DWORD err = h ? 0 : GetLastError();
    log_line("[OpenService]  '%S'  ->  %s (err=%lu)", svc ? svc : L"(null)",
             h ? "FOUND" : "MISSING", err);
    return h;
}

static BOOL WINAPI hk_QueryServiceStatusEx(SC_HANDLE h, SC_STATUS_TYPE lvl,
        LPBYTE buf, DWORD cb, LPDWORD need)
{
    if (g_spoofAc && h == FAKE_SVC) {
        DWORD state = g_acDone ? SERVICE_STOPPED : SERVICE_RUNNING;   // stop after update
        if (buf && cb >= sizeof(SERVICE_STATUS_PROCESS)) {
            SERVICE_STATUS_PROCESS *s = (SERVICE_STATUS_PROCESS*)buf;
            ZeroMemory(s, sizeof(*s));
            s->dwServiceType  = SERVICE_WIN32_OWN_PROCESS;
            s->dwCurrentState = state;
            s->dwProcessId    = g_acDone ? 0 : GetCurrentProcessId();
        }
        if (need) *need = sizeof(SERVICE_STATUS_PROCESS);
        log_line("[QuerySvcStat] fake handle  ->  SPOOFED %s", g_acDone ? "STOPPED" : "RUNNING");
        return TRUE;
    }
    BOOL r = real_QueryServiceStatusEx(h, lvl, buf, cb, need);
    DWORD state = 0;
    if (r && buf && cb >= sizeof(SERVICE_STATUS_PROCESS))
        state = ((SERVICE_STATUS_PROCESS*)buf)->dwCurrentState;   // 4 = RUNNING
    log_line("[QuerySvcStat] handle=%p  ok=%d  state=%lu", h, r, state);
    return r;
}

static BOOL WINAPI hk_CloseServiceHandle(SC_HANDLE h)
{
    if (g_spoofAc && h == FAKE_SVC) return TRUE;   // never pass our sentinel to the real API
    return real_CloseServiceHandle(h);
}

typedef BOOL (WINAPI *StartServiceW_t)(SC_HANDLE, DWORD, LPCWSTR*);
static StartServiceW_t real_StartServiceW = NULL;
static BOOL WINAPI hk_StartServiceW(SC_HANDLE h, DWORD n, LPCWSTR *argv)
{
    if (g_spoofAc && h == FAKE_SVC) { log_line("[StartService] fake handle -> SPOOFED started"); return TRUE; }
    return real_StartServiceW(h, n, argv);
}

#define FAKE_KEY ((HKEY)(ULONG_PTR)0xDACE0001)
typedef LSTATUS (APIENTRY *RegQueryValueExW_t)(HKEY, LPCWSTR, LPDWORD, LPDWORD, LPBYTE, LPDWORD);
typedef LSTATUS (APIENTRY *RegCloseKey_t)(HKEY);
static RegQueryValueExW_t real_RegQueryValueExW = NULL;
static RegCloseKey_t      real_RegCloseKey      = NULL;

// Track REAL AC registry keys (capture mode) so we can log the driver config
// the real driver writes: DriverConnectionPort, sid, dpi-*, etc.
static HKEY g_acKeys[32]; static volatile LONG g_acKeyN = 0;
static bool ac_key_known(HKEY k){ for (LONG i=0;i<g_acKeyN;i++) if (g_acKeys[i]==k) return true; return false; }
static void ac_key_add(HKEY k){ if (k && !ac_key_known(k)) { LONG i=InterlockedIncrement(&g_acKeyN)-1; if (i<32) g_acKeys[i]=k; } }

static LSTATUS APIENTRY hk_RegOpenKeyExW(HKEY root, LPCWSTR sub, DWORD opt, REGSAM sam, PHKEY out)
{
    if (g_spoofAc && sub && wstr_has_i(sub, L"Denuvo Anti-Cheat")) {
        if (out) *out = FAKE_KEY;
        log_line("[RegOpenKey]   '%S'  ->  SPOOFED present", sub);
        return ERROR_SUCCESS;
    }
    LSTATUS s = real_RegOpenKeyExW(root, sub, opt, sam, out);
    if (sub && trace_interesting(sub)) {
        log_line("[RegOpenKey]   '%S'  ->  %s", sub, s == 0 ? "ok" : "MISSING");
        if (s == 0 && out) ac_key_add(*out);      // capture: remember this real AC key
    }
    return s;
}

// Present the spoofed driver service as a valid kernel driver.
static LSTATUS APIENTRY hk_RegQueryValueExW(HKEY h, LPCWSTR name, LPDWORD res,
        LPDWORD type, LPBYTE data, LPDWORD cb)
{
    if (g_spoofAc && h == FAKE_KEY) {
        auto retDword = [&](DWORD v)->LSTATUS {
            if (type) *type = REG_DWORD;
            if (cb) { DWORD have = *cb; *cb = 4; if (data) { if (have < 4) return ERROR_MORE_DATA; *(DWORD*)data = v; } }
            return ERROR_SUCCESS;
        };
        auto retSz = [&](const wchar_t *s)->LSTATUS {
            DWORD n = (DWORD)((wcslen(s) + 1) * 2);
            if (type) *type = REG_SZ;
            if (cb) { DWORD have = *cb; *cb = n; if (data) { if (have < n) return ERROR_MORE_DATA; memcpy(data, s, n); } }
            return ERROR_SUCCESS;
        };
        if (name && _wcsicmp(name, L"Type") == 0)          { log_line("[RegQuery] Type=1 (kernel driver)"); return retDword(1); }
        if (name && _wcsicmp(name, L"Start") == 0)         return retDword(3);
        if (name && _wcsicmp(name, L"ErrorControl") == 0)  return retDword(1);
        if (name && _wcsicmp(name, L"ImagePath") == 0)     return retSz(L"\\??\\C:\\Users\\owner\\Documents\\PC\\warlander\\ac_fake\\denuvo-anti-cheat.sys");
        if (name && _wcsicmp(name, L"DriverConnectionPort") == 0) { log_line("[RegQuery] DriverConnectionPort -> spoofed name"); return retSz(L"DenuvoAntiCheatPort"); }
        log_line("[RegQuery] '%S' on fake key -> not found", name ? name : L"(null)");
        return ERROR_FILE_NOT_FOUND;
    }
    LSTATUS s = real_RegQueryValueExW(h, name, res, type, data, cb);
    // Capture mode: log the REAL driver config values as they are read.
    if (ac_key_known(h) && s == ERROR_SUCCESS && data && cb && type) {
        if (*type == REG_SZ || *type == REG_EXPAND_SZ)
            log_line("[RegCapture]  %S = \"%S\"", name ? name : L"(default)", (wchar_t*)data);
        else if (*type == REG_DWORD && *cb >= 4)
            log_line("[RegCapture]  %S = 0x%08lX (dword)", name ? name : L"(default)", *(DWORD*)data);
        else {
            char hex[200]; DWORD m = (*cb < 48 ? *cb : 48), o = 0;
            for (DWORD i = 0; i < m; i++) o += snprintf(hex + o, sizeof(hex) - o, "%02X ", data[i]);
            log_line("[RegCapture]  %S = [%lu bytes type %lu] %s", name ? name : L"(default)", *cb, *type, hex);
        }
    }
    return s;
}

static LSTATUS APIENTRY hk_RegCloseKey(HKEY h)
{
    if (g_spoofAc && h == FAKE_KEY) return ERROR_SUCCESS;
    return real_RegCloseKey(h);
}

static NTSTATUS NTAPI hk_LdrGetProcedureAddress(PVOID base, AnsiStr *name, ULONG ord, PVOID *addr)
{
    NTSTATUS st = real_LdrGetProcedureAddress(base, name, ord, addr);
    if (name && name->Buffer) {
        const char *n = name->Buffer;
        // log every export resolved from a known AC module (the contract), plus
        // any obviously-AC-named symbol resolved from anywhere.
        if (ac_mod_known(base) || strstr(n, "denuvo") || strstr(n, "runtimeApi") || strstr(n, "ac_api"))
            log_line("[GetProcAddr]  %s  (module %p)  ->  status=0x%08lX addr=%p",
                     n, base, (unsigned long)st, addr ? *addr : NULL);
    } else if (ac_mod_known(base)) {
        log_line("[GetProcAddr]  #%lu (ordinal, module %p)  ->  status=0x%08lX",
                 (unsigned long)ord, base, (unsigned long)st);
    }
    return st;
}

static void hook_one(HMODULE mod, const char *name, void *detour, void **orig)
{
    if (!mod) { log_line("[trace] module missing for %s", name); return; }
    void *tgt = (void*)GetProcAddress(mod, name);
    if (!tgt) { log_line("[trace] %s not found", name); return; }
    MH_STATUS a = MH_CreateHook(tgt, detour, orig);
    MH_STATUS b = (a == MH_OK) ? MH_EnableHook(tgt) : a;
    log_line("[trace] hook %-14s %s", name, (a == MH_OK && b == MH_OK) ? "ok" : "FAILED");
}

// Fake "\\.\pipe\DenuvoUpdateService": emulate the update service's protocol.
//   launcher -> type 3 (clean-check request)  ; we -> type 4 [.. clean=1]
//   launcher -> type 0 (update request)       ; we -> type 1 (update success)
// Message = 4-byte little-endian type + typed body (no crypto). After the update
// exchange we set g_acDone so the spoofed service reports STOPPED (the launcher
// then breaks its "waiting for update service to stop" loop).
static DWORD WINAPI pipe_server_thread(LPVOID)
{
    for (;;) {
        HANDLE p = CreateNamedPipeA("\\\\.\\pipe\\DenuvoUpdateService",
            PIPE_ACCESS_DUPLEX,
            PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT,
            PIPE_UNLIMITED_INSTANCES, 65536, 65536, 0, NULL);
        if (p == INVALID_HANDLE_VALUE) { Sleep(500); continue; }
        BOOL ok = ConnectNamedPipe(p, NULL) ? TRUE : (GetLastError() == ERROR_PIPE_CONNECTED);
        if (ok) {
            log_line("[pipe] client connected to DenuvoUpdateService");
            BYTE buf[65536]; DWORD n = 0;
            while (ReadFile(p, buf, sizeof(buf), &n, NULL) && n >= 4) {
                DWORD type = *(DWORD*)buf;
                log_line("[pipe] recv msg type=%lu (%lu bytes)", type, n);
                BYTE resp[16]; DWORD rl = 0;
                if (type == 3) {                       // clean-check request
                    BYTE r[] = { 4,0,0,0, 0x00, 0x01 };            // type 4, clean=1
                    memcpy(resp, r, sizeof(r)); rl = sizeof(r);
                    log_line("[pipe]   -> clean-check response (clean=1)");
                } else if (type == 0) {                // update request
                    // type 1 = update success. offset6 (=v61) MUST be 0 so the
                    // launcher skips its "wait for update service to stop" loop.
                    BYTE r[] = { 1,0,0,0, 0x00,0x00,0x00,0x00,0x00 };
                    memcpy(resp, r, sizeof(r)); rl = sizeof(r);
                    log_line("[pipe]   -> update SUCCESS (no wait-for-stop)");
                } else {
                    log_line("[pipe]   unknown msg type %lu -> closing", type);
                    break;
                }
                DWORD w = 0; WriteFile(p, resp, rl, &w, NULL); FlushFileBuffers(p);
            }
            log_line("[pipe] client disconnected (err=%lu)", GetLastError());
        }
        DisconnectNamedPipe(p); CloseHandle(p);
    }
    return 0;
}

// Force the runtime's driver-handshake exports to report SUCCESS once the
// runtime maps in (your original patch's idea: runtimeApiDriverHandshakeStatus
// 1=SUCCESS). If the game trusts these instead of re-verifying via the driver,
// this satisfies it with no driver present.
static unsigned long long WINAPI ret_one(void) { return 1; }
static DWORD WINAPI runtime_hook_thread(LPVOID)
{
    for (int i = 0; i < 1200; i++) {                 // watch up to ~60s
        HMODULE h = GetModuleHandleW(L"denuvo-anti-cheat-runtime.dll");
        if (h) {
            const char *names[] = { "runtimeApiDriverHandshakeStatus", "runtimeApiDriverHandshake",
                                    "runtimeApiDriverHello", "runtimeApiInit", "runtimeApiInit2" };
            int ok = 0, found = 0;
            for (const char *n : names) {
                void *t = (void *)GetProcAddress(h, n);
                if (!t) continue;
                found++;
                void *orig = NULL;
                if (MH_CreateHook(t, (void *)ret_one, &orig) == MH_OK && MH_EnableHook(t) == MH_OK) ok++;
            }
            log_line("[rthook] runtime mapped @%p, forced %d/%d handshake exports -> 1", h, ok, found);
            return 0;
        }
        Sleep(50);
    }
    log_line("[rthook] runtime never observed");
    return 0;
}

// Observe the runtime<->driver channel. We set the registry DriverConnectionPort
// to "DenuvoAntiCheatPort"; if the runtime treats it as a named pipe it will
// connect here and we can finally SEE the driver protocol (crypto or, like the
// update service, plain). Logs every byte; replies with a small echo to keep it
// talking so we can watch the full exchange.
static DWORD WINAPI driver_pipe_thread(LPVOID)
{
    for (;;) {
        HANDLE p = CreateNamedPipeA("\\\\.\\pipe\\DenuvoAntiCheatPort",
            PIPE_ACCESS_DUPLEX,
            PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT,
            PIPE_UNLIMITED_INSTANCES, 65536, 65536, 0, NULL);
        if (p == INVALID_HANDLE_VALUE) { Sleep(500); continue; }
        BOOL ok = ConnectNamedPipe(p, NULL) ? TRUE : (GetLastError() == ERROR_PIPE_CONNECTED);
        if (ok) {
            log_line("[DRVpipe] !!! runtime connected to the DRIVER port (it IS a pipe) !!!");
            BYTE buf[65536]; DWORD n = 0;
            while (ReadFile(p, buf, sizeof(buf), &n, NULL) && n > 0) {
                char hex[400]; int m = (int)(n < 96 ? n : 96), o = 0;
                for (int i = 0; i < m; i++) o += snprintf(hex + o, sizeof(hex) - o, "%02X ", buf[i]);
                log_line("[DRVpipe] recv %lu bytes: %s%s", n, hex, n > 96 ? "..." : "");
                DWORD w = 0; WriteFile(p, buf, (n < 8 ? n : 8), &w, NULL); FlushFileBuffers(p);
            }
            log_line("[DRVpipe] disconnected (err=%lu)", GetLastError());
        }
        DisconnectNamedPipe(p); CloseHandle(p);
    }
    return 0;
}

static void init_boot_trace(void)
{
    MH_Initialize();   // idempotent; kiero also calls this and ignores the result
    if (g_spoofAc) {
        CreateThread(NULL, 0, pipe_server_thread, NULL, 0, NULL);
        CreateThread(NULL, 0, runtime_hook_thread, NULL, 0, NULL);
        CreateThread(NULL, 0, driver_pipe_thread, NULL, 0, NULL);
    }
    HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
    HMODULE kbase = GetModuleHandleW(L"kernelbase.dll");   // CreateFileW/CreateProcessW live here
    HMODULE wt    = LoadLibraryW(L"wintrust.dll");
    log_line("=== boot trace: watching for Denuvo AC runtime/stub/signature activity ===");
    hook_one(ntdll, "LdrLoadDll",     (void*)hk_LdrLoadDll,     (void**)&real_LdrLoadDll);
    hook_one(ntdll, "NtCreateFile",   (void*)hk_NtCreateFile,   (void**)&real_NtCreateFile);
    hook_one(ntdll, "NtOpenFile",     (void*)hk_NtOpenFile,     (void**)&real_NtOpenFile);
    hook_one(kbase, "CreateFileW",    (void*)hk_CreateFileW,    (void**)&real_CreateFileW);
    hook_one(kbase, "CreateProcessW", (void*)hk_CreateProcessW, (void**)&real_CreateProcessW);
    hook_one(wt,    "WinVerifyTrust", (void*)hk_WinVerifyTrust, (void**)&real_WinVerifyTrust);

    // AC install-decision gate.
    HMODULE adv = LoadLibraryW(L"advapi32.dll");
    hook_one(adv,   "OpenServiceW",         (void*)hk_OpenServiceW,         (void**)&real_OpenServiceW);
    hook_one(adv,   "QueryServiceStatusEx", (void*)hk_QueryServiceStatusEx, (void**)&real_QueryServiceStatusEx);
    hook_one(adv,   "CloseServiceHandle",   (void*)hk_CloseServiceHandle,   (void**)&real_CloseServiceHandle);
    hook_one(adv,   "StartServiceW",        (void*)hk_StartServiceW,        (void**)&real_StartServiceW);
    hook_one(adv,   "RegOpenKeyExW",        (void*)hk_RegOpenKeyExW,        (void**)&real_RegOpenKeyExW);
    hook_one(adv,   "RegQueryValueExW",     (void*)hk_RegQueryValueExW,     (void**)&real_RegQueryValueExW);
    hook_one(adv,   "RegCloseKey",          (void*)hk_RegCloseKey,          (void**)&real_RegCloseKey);
    hook_one(ntdll, "LdrGetProcedureAddress",(void*)hk_LdrGetProcedureAddress,(void**)&real_LdrGetProcedureAddress);
    HMODULE sh = LoadLibraryW(L"shell32.dll");
    hook_one(sh,    "ShellExecuteExW",      (void*)hk_ShellExecuteExW,      (void**)&real_ShellExecuteExW);
}

// ============================================================================
//  Worker thread
// ============================================================================
static DWORD WINAPI init_thread(LPVOID)
{
    InitializeCriticalSection(&g_setLock);
    load_config();
    open_console();

    // Persistent log file.
    wchar_t path[MAX_PATH]; get_exe_dir(path, MAX_PATH);
    wcscat_s(path, MAX_PATH, L"warlander_proxy.log");
    _wfopen_s(&g_logFile, path, L"w");

    log_line("=== Warlander d3d12 proxy loaded ===");
    log_line("capturing  %S  ->  %S:%d  (strip_tls=%d, overlay=%d, console=%d)",
             g_targetHost, g_redirectHost, g_redirectPort, g_stripTls, g_useOverlay, g_useConsole);

    // Install the boot trace / AC spoof hooks as early as possible.
    if (g_traceBoot || g_spoofAc) init_boot_trace();

    HMODULE wh = LoadLibraryW(L"winhttp.dll");
    real_WinHttpConnect     = (WinHttpConnect_t)     GetProcAddress(wh, "WinHttpConnect");
    real_WinHttpOpenRequest = (WinHttpOpenRequest_t) GetProcAddress(wh, "WinHttpOpenRequest");
    real_WinHttpSendRequest = (WinHttpSendRequest_t) GetProcAddress(wh, "WinHttpSendRequest");

    HMODULE exe = GetModuleHandleW(NULL);
    void *o1 = iat_hook(exe, "winhttp.dll", "WinHttpConnect",     (void*)real_WinHttpConnect,     (void*)my_WinHttpConnect);
    void *o2 = iat_hook(exe, "winhttp.dll", "WinHttpOpenRequest", (void*)real_WinHttpOpenRequest, (void*)my_WinHttpOpenRequest);
    void *o3 = iat_hook(exe, "winhttp.dll", "WinHttpSendRequest", (void*)real_WinHttpSendRequest, (void*)my_WinHttpSendRequest);
    if (o1) real_WinHttpConnect     = (WinHttpConnect_t)o1;
    if (o2) real_WinHttpOpenRequest = (WinHttpOpenRequest_t)o2;
    if (o3) real_WinHttpSendRequest = (WinHttpSendRequest_t)o3;

    log_line("winhttp IAT hooks: connect=%s openrequest=%s sendrequest=%s",
             o1 ? "ok" : "MISS", o2 ? "ok" : "MISS", o3 ? "ok" : "MISS");
    if (!o1 && !o2 && !o3)
        log_line("WARNING: no winhttp imports patched - PlayFab may use a different HTTP path.");

    init_overlay();
    return 0;
}

// ============================================================================
//  DllMain
// ============================================================================
BOOL WINAPI DllMain(HINSTANCE hInst, DWORD reason, LPVOID)
{
    if (reason == DLL_PROCESS_ATTACH) {
        DisableThreadLibraryCalls(hInst);
        CreateThread(NULL, 0, init_thread, NULL, 0, NULL);
    }
    return TRUE;
}
