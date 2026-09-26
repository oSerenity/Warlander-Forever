# Warlander offline via hosts-file redirect (no Fiddler)

Redirect the game's PlayFab host to the local backend at the OS name-resolution
layer. Nothing in `warlander.exe` is modified — this only changes where the
hostname `2377d.playfabapi.com` resolves, and serves it locally over HTTPS with
a certificate the machine trusts.

```
 warlander.exe --> resolves 2377d.playfabapi.com
        │  hosts file says: 127.0.0.1
        ▼
 https://127.0.0.1:443  (saz_backend.py --https, cert trusted)
        │
        ▼
 captured PlayFab responses from the .saz
```

The game still needs **Denuvo Anti-Cheat present to launch** (it was not
patched), so if you uninstalled DAC, restore it first:
Steam → Warlander → Properties → Installed Files → **Verify integrity**.

## Steps

### 1. Trust the local certificate  (no admin needed — per-user store)
The backend serves TLS with `backend\certs\cert.pem` (CN/SAN =
`2377d.playfabapi.com`). Import it into your user's Trusted Root so the game's
WinHTTP accepts it:

```bat
certutil -user -addstore -f Root "%~dp0backend\certs\warlander-playfab-ca.cer"
```
(or run, from this folder:
`certutil -user -addstore -f Root backend\certs\warlander-playfab-ca.cer`)

To remove later: `certutil -user -delstore Root 2377d.playfabapi.com`

### 2. Point the hostname at localhost  (needs an elevated editor)
Add one line to `C:\Windows\System32\drivers\etc\hosts`. Open Notepad **as
Administrator**, File ▸ Open that path, and append:

```
127.0.0.1    2377d.playfabapi.com
```

Save. Verify from any prompt: `ping 2377d.playfabapi.com` should now reply from
`127.0.0.1`.

To undo later: delete that line from the hosts file.

### 3. Make sure Fiddler is NOT capturing
This method and Fiddler are mutually exclusive. In Fiddler press **F12** to turn
capture OFF (if the system proxy is on, it would grab the traffic before the
hosts file matters). The `CustomRules.js` redirect rule is harmless while
capture is off.

### 4. Start the HTTPS backend on 443
```bat
run_backend_https.bat
```
It prints `Listening on https://127.0.0.1:443`.

### 5. Launch Warlander from Steam
Its PlayFab calls now resolve to `127.0.0.1`, hit the local HTTPS backend, and
are answered from the capture.

## Notes / limits

- **Same gameplay ceiling as the Fiddler method:** login/menu/inventory/
  progression can be served from the capture; live PvPvE matches need the dead
  realtime/matchmaking servers and are not replayable. This makes the *client*
  run against a local backend, not a fully playable match.
- **DAC must stay installed** — this method deliberately doesn't touch the exe
  or the anti-cheat, so the game's launch requirement is unchanged.
- If port 443 fails to bind, something else holds it (`netstat -ano | find
  ":443 "`); stop that or pass `--port` and redirect that port instead.
- Only `2377d.playfabapi.com` is redirected; DAC's own Denuvo endpoints and
  everything else resolve normally.
