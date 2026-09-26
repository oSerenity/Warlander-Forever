# Warlander d3d12 proxy + local PlayFab backend

> ⚠️ **The d3d12.dll injection does NOT work on Warlander — it ships Denuvo
> Anti-Cheat.** Denuvo's anti-tamper crashes the game (`warlander.exe+0x10dda61`)
> whenever *any* `d3d12.dll` — this proxy, or even the genuine system file — is
> in the game folder. Confirmed by control tests (vanilla runs; passthrough and
> genuine-copy both crash identically). **Use the network-layer redirect via
> Fiddler instead — see [FIDDLER_SETUP.md](FIDDLER_SETUP.md).** The backend and
> the analysis below still apply; only the DLL-injection front end is unusable
> here. The proxy source is kept for reference / for a non-anti-cheat target.


A `d3d12.dll` proxy that loads into `warlander.exe` and:

- draws an **in-game overlay log window** on top of the game (ImGui via a D3D12
  Present hook — toggle with **INSERT**), and/or mirrors the log to a **console
  window that appears when the game boots**;
- **redirects the PlayFab backend** (`2377d.playfabapi.com`) to a local server
  so you can watch and replay the game's network traffic.

## How it works

```
 warlander.exe
   │  loads d3d12.dll from its own folder (our proxy)  ── every real d3d12
   │                                                       export is forwarded
   │                                                       to d3d12_real.dll
   ├─ overlay:  kiero + MinHook hook  IDXGISwapChain::Present /
   │            ID3D12CommandQueue::ExecuteCommandLists / ResizeBuffers,
   │            then draw an ImGui log window each frame  (INSERT toggles it)
   │
   └─ network:  WinHTTP calls (PlayFab XPlatCppSdk) are IAT-hooked in the exe
          WinHttpConnect("2377d.playfabapi.com", 443)
                       │  rewritten →
          WinHttpConnect("127.0.0.1", 8080)   + HTTPS downgraded to HTTP
                       │
                       ▼
          saz_backend.py  ── replays the responses captured in the .saz
```

The game statically imports WinHTTP (14 functions), which is exactly what the
PlayFab `XPlatCppSdk` uses on Windows, so a plain IAT hook is enough — no
trampolines for the network side. Redirected requests are downgraded to plain
HTTP so the local backend needs no TLS certificate.

## Files

| File | Purpose |
|------|---------|
| `d3d12_proxy.cpp`        | the proxy DLL: forwarders, WinHTTP redirect, D3D12 overlay |
| `build.bat`              | compile with MSVC → `build\d3d12.dll` |
| `install.bat`            | deploy next to `warlander.exe` |
| `proxy.ini`              | runtime config |
| `backend\saz_backend.py` | local PlayFab replay server built from the `.saz` |
| `run_backend.bat`        | start the backend on `127.0.0.1:8080` |
| `thirdparty\`            | Dear ImGui, kiero, MinHook (fetched from GitHub, MIT) |

## Quick start

1. **Build the proxy**
   ```bat
   build.bat
   ```
   Produces `build\d3d12.dll` (compiles the proxy + ImGui + kiero + MinHook).
   Requires Visual Studio 2022/18 — the script calls `vcvars64.bat`; edit its
   path in `build.bat` if yours differs.

2. **Install it next to the game**
   ```bat
   install.bat
   ```
   Copies the genuine `C:\Windows\System32\d3d12.dll` to `d3d12_real.dll` (so
   real rendering still works), then drops our `d3d12.dll` and `proxy.ini` into
   the game folder.

3. **Start the local backend**
   ```bat
   run_backend.bat
   ```
   Loads the `.saz` and listens on `http://127.0.0.1:8080`.

4. **Launch `warlander.exe`.**
   - The **overlay** appears on top of the game; press **INSERT** to show/hide.
   - If `console = 1`, a **Warlander Proxy** console window also opens on boot.
   - Everything is also written to `warlander_proxy.log` next to the exe:
     ```
     === Warlander d3d12 proxy loaded ===
     capturing 2377d.playfabapi.com -> 127.0.0.1:8080 (strip_tls=1, overlay=1, console=1)
     winhttp IAT hooks: connect=ok openrequest=ok sendrequest=ok
     [overlay] D3D12 Present/ExecuteCommandLists/ResizeBuffers hooked.
     [connect] 2377d.playfabapi.com:443  ->  127.0.0.1:8080
     [request] POST /Client/LoginWithSteam?sdk=XPlatCppSdk-3.151.250214
     [body]    {"CreateAccount":false,...}
     ```

## proxy.ini

```ini
[proxy]
target_host   = 2377d.playfabapi.com   ; host to capture
redirect_host = 127.0.0.1              ; where to send it
redirect_port = 8080                   ; local backend port
strip_tls     = 1                      ; downgrade HTTPS->HTTP for the backend
log_bodies    = 1                      ; dump request JSON bodies
overlay       = 1                      ; in-game ImGui overlay (INSERT toggles)
console       = 1                      ; also mirror to a console + log file
topmost       = 1                      ; keep the console window on top
```

- **Just watch traffic (no local server):** set `strip_tls = 0` and point
  `redirect_host` at a real HTTPS proxy (e.g. Fiddler), or leave the redirect
  off. With `strip_tls = 1` and no backend running, PlayFab calls simply fail
  to connect (visible in the log) — the log still shows what the game tried to
  send.
- **Overlay not showing?** Some games only allow overlays in
  *borderless/windowed* mode, not exclusive fullscreen — switch the game to
  borderless. The `console = 1` log is the reliable fallback either way.

## The local backend (`saz_backend.py`)

Replays the `.saz`:

- `/CloudScript/ExecuteFunction` is matched by the request's `FunctionName`
  (≈30 distinct cloud scripts — `HeartBeat`, `GetTopMenuInfo`, `GetDigAreaList`,
  `BuyItem`, …), so each gets its own captured reply.
- Every other endpoint (`LoginWithSteam`, `GetUserInventory`,
  `UpdateUserData`, leaderboards, lobby/match, …) is matched by URL path.
- Unmatched calls return a harmless `{"code":200,...}` stub and are logged as
  `[MISS]` so you can see what still needs a real implementation.

Run it standalone against any capture:
```bat
python backend\saz_backend.py "C:\path\to\capture.saz" --port 8080
```

## Notes & limits

- **Replay, not a live server.** The backend returns the *recorded* responses;
  stateful flows (buy an item and see it persist) won't update until you
  implement them in `saz_backend.py`.
- The overlay needs `d3dcompiler_47.dll` (ImGui compiles its shaders at load);
  it ships with Windows 10/11 in System32, so no action is normally needed.
- Only the PlayFab host is redirected. Other hosts in the capture
  (`ac-survey.codefusion.technology`, SignalR pubsub, Party voice) are untouched.
- To uninstall: delete `d3d12.dll` from the game folder (keep or delete
  `d3d12_real.dll`).
- **Anti-cheat:** this injects a DLL and hooks the exe. Warlander's captured
  traffic shows PlayFab + a survey SDK, no kernel anti-cheat, but only use this
  offline / against your own local backend — not on live multiplayer services.
