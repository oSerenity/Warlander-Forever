# Warlander PlayFab redirect via Fiddler (the working method)

The in-process `d3d12.dll` proxy **does not work on Warlander** — the game runs
**Denuvo Anti-Cheat**, whose anti-tamper terminates the process (crash at
`warlander.exe+0x10dda61`) the instant *any* `d3d12.dll` — proxy or even the
genuine system file — is present in the game folder. Verified by control tests;
see the README. Injecting into the process is exactly what Denuvo prevents, so
we redirect at the **network layer** instead, which touches neither the game
binary nor the process.

Your `.saz` was captured with Fiddler, so the game already routes its PlayFab
WinHTTP traffic through Fiddler and already trusts Fiddler's root certificate.
We reuse that.

## One-time setup (already done for you)

1. **Local backend** — `run_backend.bat` starts `saz_backend.py` on
   `http://127.0.0.1:8099` and replays the `.saz` (CloudScript matched by
   `FunctionName`). Fiddler Classic uses 8080 on this machine, so the backend
   uses 8099.

2. **Fiddler redirect rule** — added to
   `Documents\Fiddler2\Scripts\CustomRules.js` inside `OnBeforeRequest`:

   ```javascript
   var WARLANDER_REDIRECT = true;
   if (WARLANDER_REDIRECT && oSession.HostnameIs("2377d.playfabapi.com")) {
       oSession["ui-color"] = "orange";
       oSession["ui-bold"]  = "warlander";
       oSession.fullUrl = oSession.fullUrl.Replace(
           "https://2377d.playfabapi.com", "http://127.0.0.1:8099");
   }
   ```

   `fullUrl.Replace` preserves the HTTP method and POST body, which the backend
   needs to read the CloudScript `FunctionName`. A timestamped backup of your
   original `CustomRules.js` sits next to it.

## Each time you want the redirect

1. Start the backend:
   ```
   tools\proxy\run_backend.bat
   ```
2. In **Fiddler**:
   - **Capture Traffic ON** — press `F12` (or File ▸ Capture Traffic).
   - **Decrypt HTTPS ON** — Tools ▸ Options ▸ HTTPS ▸ *Decrypt HTTPS traffic*
     (leave it as it was when you made the capture).
3. Launch Warlander from Steam normally.
4. PlayFab calls now show **orange/bold** in Fiddler and hit the local backend —
   the backend console prints `[HIT ]` / `[MISS]` per request.

## Turning it off

- Flip `WARLANDER_REDIRECT` to `false` in `CustomRules.js` (Fiddler reloads on
  save), or turn Fiddler capture off (`F12`). The game then talks to the real
  PlayFab servers again.

## Notes

- The backend is **replay-only**; unmatched calls return a harmless stub logged
  as `[MISS]`. Extend `saz_backend.py` for stateful behaviour.
- If PlayFab calls don't appear in Fiddler: capture is off, or the game process
  isn't using the WinINet proxy — confirm `F12` capture is on and relaunch.
- Do **not** put any `d3d12.dll` back in the game folder — Denuvo will crash it.
