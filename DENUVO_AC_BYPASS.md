# Warlander — Denuvo Anti-Cheat boot analysis & user-mode bypass

Research notes for a **preservation** effort on Warlander (Steam appid `1675900`),
whose servers shut down **2026-01-20**. The game is delisted, offline-only, and
gates launch on Denuvo Anti-Cheat. This documents how far the AC gate can be
defeated **entirely in user mode with nothing installed**, the reverse-engineered
service protocol, and the exact point where a zero-install boot becomes impossible.

All of this rides on the existing `d3d12.dll` proxy (see `README.md`). The AC work
is gated behind two `proxy.ini` flags — `trace_boot` (observe) and `spoof_ac`
(intervene) — both **off** by default.

---

## 1. What Warlander ships

Denuvo Anti-Cheat **build 1220**, built 2026-02-07, all signed by Denuvo GmbH
(driver counter-signed WHQL by Microsoft):

| Component | File | Version |
|---|---|---|
| Runtime (injectable) | `denuvo-anti-cheat-runtime.dll` | **7.2.0.1220** |
| Kernel driver | `denuvo-anti-cheat.sys` | 6.3.5.1220 (WHQL) |
| Update service / installer | `denuvo-anti-cheat-update-service(.exe/-launcher.dll)` | 6.1.1.1220 |
| Crash reporter | `denuvo-anti-cheat-crash-report.exe` | 4.3.5.1220 |

The AC client is compiled **inside `warlander.exe`** behind Denuvo's DRM VM; its
imports are hidden, so it must be observed dynamically. Captured binaries live in
`Desktop\dump`; the runtime is Denuvo-obfuscated (Hex-Rays yields nothing on
`denuvo_ac_api_create`), but **the update-service launcher is NOT obfuscated** and
was fully decompiled — that is what made the protocol legible.

The dev **api-stub** trick does **not** work on retail: `warlander.exe` loads
`denuvo-anti-cheat-api-stub.dll` only to print the "stub notice" warning and never
calls its exports (verified across launches — the stub's `denuvo_ac_api_create`
was never invoked). Retail is hardwired to the real runtime+driver path.

---

## 2. The AC boot flow (observed via `trace_boot=1`)

```
warlander.exe (DRM VM)
  └─ LoadLibrary("denuvo-anti-cheat-api-stub.dll")      → absent → warning only
  └─ OpenServiceW("Denuvo Anti-Cheat Update Service")   → missing → must install
  └─ extract update-service-launcher.dll to %TEMP%, load it
       launcher:
         ├─ save runtime/.sys/installer into the game folder
         ├─ "Update service not installed" → ShellExecuteExW(runas)
         │      "Denuvo Anti-Cheat Installer.exe" install <txn> <runtime> <sys> <launcher> <crash>
         │      → UAC → installs the kernel driver + service   ★ THE REAL GATE
         └─ (if service present) connect \\.\pipe\DenuvoUpdateService
                ├─ send  clean-check request  (msg type 3)
                ├─ recv  clean-check response (msg type 4, bool "clean")
                ├─ send  update request        (msg type 0)
                └─ recv  update response        (type 1 success / type 2 failure+reason)
  └─ load injectable runtime from
        C:\Program Files\Denuvo Anti-Cheat\<txn-guid>\denuvo-anti-cheat-runtime.dll
  └─ runtime reads HKLM\...\Services\Denuvo Anti-Cheat : DriverConnectionPort, sid, dpi-*
  └─ runtime ⇄ driver handshake over that port          ★ signed, kernel, direct-syscall
```

Failure diagnostics surface as `crash-report.exe -error "…component=X…"` and in the
launcher's own `%TEMP%\denuvo-anti-cheat-update-service-launcher-*.log`.

---

## 3. The user-mode bypass (`spoof_ac=1`)

Each layer below is defeated in-process by the proxy, **no install, no admin**.
Implemented in `d3d12_proxy.cpp` via MinHook inline hooks + a fake pipe server.

| # | Gate | Hook / technique | Result |
|---|------|------------------|--------|
| 1 | api-stub warning | (n/a — retail ignores the stub) | — |
| 2 | `OpenServiceW("…Update Service")` | return a sentinel handle `FAKE_SVC`; `QueryServiceStatusEx`→RUNNING | service looks present |
| 3 | elevated installer launch | `ShellExecuteExW` + `CreateProcessW`: rewrite `Denuvo Anti-Cheat Installer.exe` → `cmd /c exit 0` | no UAC, no install |
| 4 | `C:\Program Files\Denuvo Anti-Cheat\…` files | redirect: rewrite the path in `LdrLoadDll` **and** `NtCreateFile`/`NtOpenFile` to `ac_fake\…` (incl. the `<txn-guid>\` subdir) | launcher & runtime found |
| 5 | launcher IPC | fake `\\.\pipe\DenuvoUpdateService` server speaking the protocol (§4) | clean-check + update = success |
| 6 | driver registry key | `RegOpenKeyExW`→`FAKE_KEY`; `RegQueryValueExW` returns Type=1/Start=3/ImagePath/DriverConnectionPort | key looks present |
| 7 | runtime handshake export | watcher thread hooks `runtimeApiDriverHandshakeStatus` (+4) → return 1 | **no effect** (see §5) |

With 1–6 in place the **injectable runtime loads and runs (~24 threads)** — the
entire user-mode chain is bypassed with nothing installed.

---

## 4. The `\\.\pipe\DenuvoUpdateService` protocol (reverse-engineered)

Message-mode pipe. Each message = **4-byte little-endian type** + typed body,
serialized byte-by-byte. **No crypto, no nonce** — plain status messages, so the
proxy can host the server side. Decompiled from launcher `sub_18001EDD0` /
`sub_18001C020` / `sub_18001B440` / `sub_18001A7D0` / `sub_18001C400`.

| Dir | Type | Meaning | Wire bytes |
|-----|------|---------|-----------|
| launcher→svc | 3 | clean-check request | `03 00 00 00` |
| svc→launcher | 4 | clean-check response | `04 00 00 00 <b> <clean>` — byte@+5 = clean bool |
| launcher→svc | 0 | update request | `00 00 00 00` + 292-byte body (paths) |
| svc→launcher | 1 | update **success** | `01 00 00 00 <b4><b5><b6><b7><b8>` |
| svc→launcher | 2 | update **failure** | `02 00 00 00 <reason dword>` |

For type 1 the launcher takes `*success = 1` unconditionally; **byte@+6 (`v61`)
must be 0** or the launcher enters a "wait for the update service to stop" loop.
Working success reply: `01 00 00 00 00 00 00 00 00`.

---

## 5. The wall: the kernel driver (why zero-install is impossible)

After the runtime loads it must complete a **runtime ⇄ kernel-driver handshake**
over the port named in `HKLM\SYSTEM\CurrentControlSet\Services\Denuvo Anti-Cheat :
DriverConnectionPort`. This cannot be faked from user mode — three independent,
empirically-confirmed reasons:

1. **Invisible transport.** After the port name is read, there is **no**
   `NtCreateFile`/pipe/`\Device\` open our hooks can see — the runtime connects via
   a **direct syscall** (ALPC), bypassing every ntdll stub we can hook.
2. **Signed handshake.** The driver answers with a kernel-signed attestation; only
   the real signed `denuvo-anti-cheat.sys` holds the key. Forcing the runtime's
   `runtimeApiDriverHandshakeStatus` export to `1` (the "original patch" idea) has
   **zero effect** — the game does not trust that export, it trusts the channel.
3. **DSE enforced.** The launcher (`sub_18001B6F0`) checks
   `NtQuerySystemInformation(103)`/`(35)` and refuses to run with Driver Signature
   Enforcement off or a debugger present — so a fake/test-signed driver won't load.

Static RE of the runtime's connection code is blocked: `DriverConnectionPort` has
no resolvable xref and the runtime imports none of the ALPC/crypto APIs (resolved
dynamically / direct-syscalled). This is the anti-cheat's security boundary,
deliberately built to be un-observable and un-forgeable from user space.

**Only way to boot:** the real signed driver must run in the kernel — i.e. let the
game's installer run (approve the UAC), or `sc create`/`start` the driver *with*
the installer's registry/port config. That is a genuine kernel-driver install
(reversible via Denuvo's uninstaller). There is no user-mode substitute.

---

## 6. Tooling reference

- **`d3d12_proxy.cpp`** — proxy. `proxy.ini` flags:
  - `trace_boot=1` — inline-hook `LdrLoadDll`/`NtCreateFile`/`NtOpenFile`/`CreateFileW`/
    `CreateProcessW`/`WinVerifyTrust`/`OpenServiceW`/`QueryServiceStatusEx`/
    `RegOpenKeyExW`/`LdrGetProcedureAddress` and log all AC-relevant activity.
  - `spoof_ac=1` — the full §3 bypass (service/registry spoof, installer intercept,
    `\Denuvo Anti-Cheat\`→`ac_fake\` redirect, fake pipe server, runtime handshake hook).
  - Both default **0**; normal runs are just the PlayFab redirect + overlay.
- **`ac_fake\`** (in the project root) — captured AC binaries the redirect serves,
  including the `<txn-guid>\` subdir with the runtime. Inert unless `spoof_ac=1`.
- **`../filewatch/capture.ps1`** — real-time file-capture watcher (→ `Desktop\dump`)
  used to grab the transient Denuvo files as they were extracted.
- **`denuvo_stub.cpp`** — the (retail-ineffective) dev api-stub; kept for reference.

## 7. Status

Everything up to the kernel driver is defeated with zero install; the injectable
runtime loads and runs. The driver handshake is the irreducible, cryptographic,
kernel-resident gate. Booting the game requires loading the real signed driver.
Machine left clean (no AC installed); proxy left in redirect-only mode.
