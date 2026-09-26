#!/usr/bin/env python3
# ============================================================================
#  Warlander local backend  -  replays a Fiddler .saz capture.
#
#  The d3d12 proxy redirects  https://2377d.playfabapi.com  ->  127.0.0.1:8080
#  (plain HTTP).  This server answers those requests with the exact responses
#  captured in the .saz, so the game talks to a fully local PlayFab stand-in.
#
#  Matching:
#    * /CloudScript/ExecuteFunction  is keyed by the request's "FunctionName"
#      (there are ~30 distinct ones), so each cloud script gets its own reply.
#    * every other endpoint is keyed by its URL path (query string ignored).
#
#  Usage:
#    python saz_backend.py [path-to.saz] [--port 8080] [--host 127.0.0.1]
#
#  With no .saz given it looks for the manifest capture in the user's Downloads.
# ============================================================================
import sys, os, re, json, zipfile, argparse, ssl, base64, datetime, socket
import threading, queue, secrets, hashlib, struct, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Live API-call feed for the optional GUI window (--gui). Every served request
# pushes one event here; the Tkinter window drains it on the main thread.
EVENTS = queue.Queue()
def push_event(method, key, result, status, size):
    try:
        EVENTS.put_nowait({
            "ts": datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3],
            "method": method, "key": key, "result": result,
            "status": status, "size": size,
        })
    except Exception:
        pass

# Per-request console trace goes through a bounded, drained queue so a slow or
# undrained stdout (a full OS pipe, a paused/blocked console) can NEVER block a
# request handler.  A blocking print() on a full stdout would otherwise stall
# serving mid-request and look exactly like the game "hanging at login".  Under
# backpressure we drop trace lines rather than block the game.
_PRINTQ = queue.Queue(maxsize=20000)
def _print_worker():
    while True:
        msg = _PRINTQ.get()
        try:
            sys.stdout.write(msg); sys.stdout.flush()
        except Exception:
            pass
threading.Thread(target=_print_worker, daemon=True).start()
def cprint(msg=""):
    try:
        _PRINTQ.put_nowait(str(msg) + "\n")
    except queue.Full:
        pass   # drop under backpressure; serving must never block on stdout

# All request logging (recv-trace + full transaction log) is written by ONE
# background thread fed by a queue, so the request handler NEVER touches the
# filesystem inline.  Per-request file I/O (open/write/close) under the game's
# rapid login-burst was adding enough latency to back up handler threads and
# overflow the socket accept backlog -> the game's HTTP client then got "Unable
# to connect" (PFAB_ERROR).  put_nowait + drop-on-full keeps serving O(1).
_LOGQ = queue.Queue(maxsize=100000)
def _log_worker():
    while True:
        item = _LOGQ.get()
        if not item:
            continue
        path, data = item
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(data)
        except Exception:
            pass
threading.Thread(target=_log_worker, daemon=True).start()
def alog(path, data):
    try:
        _LOGQ.put_nowait((path, data))
    except queue.Full:
        pass   # drop a log line rather than slow the game down

CERT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "certs")

DEFAULT_SAZ = os.path.expanduser(
    r"~\Downloads\Warlander_Manifest_832939599428164527_API_Complete.saz")

# ---------------------------------------------------------------------------
#  Steam identity remap.  The .saz was captured from ONE Steam account; the
#  person replaying it is (almost always) a DIFFERENT account.  The login
#  response embeds the captured account's SteamID64 (inside the EntityToken's
#  "idi" field, and in any linked-account payloads).  The game sends its OWN
#  Steam session ticket, so if it cross-checks the identity that comes back
#  against the one it sent, the mismatch fails login.  Detect the currently
#  logged-in Steam user and rewrite the captured id to it everywhere.
# ---------------------------------------------------------------------------
import hashlib
CAPTURED_STEAMID   = "76561198368908346"
CAPTURED_PLAYFABID = "252D9695F430B505"   # the captured account's PlayFabId
CAPTURED_ENTITYID  = "2D7557B946226996"   # its title_player_account entity id

def _detect_current_steamid():
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam\ActiveProcess")
        au, _ = winreg.QueryValueEx(k, "ActiveUser")
        winreg.CloseKey(k)
        if au:
            return str(int(au) + 76561197960265728)
    except Exception:
        pass
    return CAPTURED_STEAMID   # fall back to no-op remap

def steamid_from_ticket(body: bytes):
    """Pull the SteamID64 the game actually authenticated with out of the binary
    Steam ticket it sends in LoginWithSteam ("SteamTicket":"<hex>")."""
    m = re.search(rb'"SteamTicket"\s*:\s*"([0-9A-Fa-f]+)"', body or b"")
    if not m:
        return None
    try:
        raw = bytes.fromhex(m.group(1).decode())
    except Exception:
        return None
    for i in range(len(raw) - 8):
        val = int.from_bytes(raw[i:i+8], "little")
        if (val >> 32) == 0x01100001 and (val & 0xFFFFFFFF):   # individual public SteamID64
            return str(val)
    return None

def _derive_identity(steamid: str):
    """Deterministically mint a PlayFabId + title_player_account entity id for a
    SteamID, so the whole replayed session is self-consistent for whoever logs in."""
    if steamid == CAPTURED_STEAMID:
        return CAPTURED_PLAYFABID, CAPTURED_ENTITYID
    h = hashlib.sha256(("warlander:" + steamid).encode()).hexdigest().upper()
    return h[:16], h[16:32]

CURRENT_STEAMID = _detect_current_steamid()
CURRENT_PLAYFABID, CURRENT_ENTITYID = _derive_identity(CURRENT_STEAMID)

def remap_identity(data: bytes) -> bytes:
    """Rewrite the captured account's identity (SteamID / PlayFabId / entity id) to
    the current user's everywhere in a response, so the session the game gets back
    is consistent with the Steam ticket it sent (fixes the half-remap that left
    idi=current but PlayFabId=captured).  WL_KEEP_CAPTURED leaves it captured, to
    A/B test whether the game cross-checks its own identity."""
    if os.environ.get("WL_KEEP_CAPTURED"):
        return data
    if CURRENT_STEAMID != CAPTURED_STEAMID:
        data = data.replace(CAPTURED_STEAMID.encode(), CURRENT_STEAMID.encode())
    if CURRENT_PLAYFABID != CAPTURED_PLAYFABID:
        data = data.replace(CAPTURED_PLAYFABID.encode(), CURRENT_PLAYFABID.encode())
    if CURRENT_ENTITYID != CAPTURED_ENTITYID:
        data = data.replace(CAPTURED_ENTITYID.encode(), CURRENT_ENTITYID.encode())
    return data

remap_steamid = remap_identity   # back-compat alias

# ---------------------------------------------------------------------------
#  SAZ parsing
# ---------------------------------------------------------------------------
def split_headers_body(raw: bytes):
    """Return (start_line, headers_dict, body_bytes) from a raw HTTP message."""
    sep = raw.find(b"\r\n\r\n")
    if sep < 0:
        sep = raw.find(b"\n\n")
        head, body = raw[:sep], raw[sep + 2:]
    else:
        head, body = raw[:sep], raw[sep + 4:]
    lines = head.replace(b"\r\n", b"\n").split(b"\n")
    start = lines[0].decode("latin1")
    hdrs = {}
    for ln in lines[1:]:
        if b":" in ln:
            k, v = ln.split(b":", 1)
            hdrs[k.decode("latin1").strip().lower()] = v.decode("latin1").strip()
    return start, hdrs, body


def request_key(path: str, body: bytes):
    """Build the lookup key for a request path + body."""
    path = path.split("?", 1)[0].rstrip("/").lower()
    if path.endswith("/cloudscript/executefunction"):
        m = re.search(rb'"FunctionName"\s*:\s*"([^"]+)"', body)
        fn = m.group(1).decode("latin1") if m else "?"
        return path + "|" + fn
    return path


# ---------------------------------------------------------------------------
#  Token freshness: the captured login is from Aug 2025, so its EntityToken has
#  expired.  The client does a LOCAL freshness check on the token's timestamps
#  (it can't verify the server signature, and nothing here does either), so we
#  just rewrite the times to "now" on every response.  This is what makes the
#  replayed LoginWithSteam actually succeed instead of failing UnknownError.
# ---------------------------------------------------------------------------
def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

def _refresh_entity_token_str(tok: str) -> str:
    """EntityToken is base64 of '<num>|<sig>|<json>'; refresh the json's times."""
    try:
        raw = base64.b64decode(tok).decode("utf-8")
        num, sig, js = raw.split("|", 2)
        d = json.loads(js)
        now = datetime.datetime.now(datetime.timezone.utc)
        # PlayFab's real EntityToken uses SECONDS precision (e.g. 2025-08-12T09:13:29Z);
        # the client's freshness parser is strict, so match it exactly (no .mmm).
        if "i"  in d: d["i"]  = _iso_s(now)
        if "fi" in d: d["fi"] = _iso_s(now)
        if "e"  in d: d["e"]  = _iso_s(now + datetime.timedelta(days=1))
        if "idi" in d and CURRENT_STEAMID != CAPTURED_STEAMID:
            d["idi"] = CURRENT_STEAMID           # Steam id the client sent
        raw2 = num + "|" + sig + "|" + json.dumps(d, separators=(",", ":"))
        return base64.b64encode(raw2.encode()).decode()
    except Exception:
        return tok

def refresh_tokens(out: bytes) -> bytes:
    """Rewrite EntityToken / TokenExpiration timestamps to current, recursively."""
    if b'"EntityToken"' not in out and b'"TokenExpiration"' not in out:
        return out
    try:
        obj = json.loads(out)
    except Exception:
        return out
    future = _iso_s(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1))
    def walk(o):
        if isinstance(o, dict):
            if isinstance(o.get("EntityToken"), str):
                o["EntityToken"] = _refresh_entity_token_str(o["EntityToken"])
            if isinstance(o.get("TokenExpiration"), str):
                o["TokenExpiration"] = future
            for v in o.values(): walk(v)
        elif isinstance(o, list):
            for v in o: walk(v)
    walk(obj)
    # Compact separators to byte-match PlayFab's real (whitespace-free) JSON.
    return json.dumps(obj, separators=(",", ":")).encode()


# Captured auth tokens carry an absolute expiry, e.g.
#   "TokenExpiration" : "2025-08-12T09:13:29Z"
# Replayed a year later that token is already dead, so the game accepts the
# HTTP 200 login but then rejects the result and never proceeds.  Re-stamp the
# expiry to a far-future date so the offline client treats the replayed token
# as still valid.  (The replay backend ignores auth entirely, so the actual
# token string is irrelevant - only the client's local expiry check matters.)
#
# Two places carry an expiry and BOTH must be bumped:
#   1. the outer   "TokenExpiration":"<iso>"   field, and
#   2. the expiry embedded INSIDE the EntityToken blob itself, which is
#      base64( "<ver>|<hmac-sig>|<json>" ) where the json has "e":"<iso>".
# The client decodes the blob and checks that inner "e", so bumping only the
# outer field is not enough.  We can't re-sign the blob (the HMAC secret is
# server-side) but nothing on this path verifies the signature.
# A login response carries FOUR independent time fields, any of which a client
# might reject as stale.  We freshen them all:
#   1. outer "TokenExpiration":"<iso>"                     -> far future
#   2. "LastLoginTime":"<iso>"                             -> now
#   3. EntityToken blob = base64("<ver>|<sig>|<json>"),
#        json "e" (expiry) -> far future,  "i"/"fi" (issued) -> now
#   4. SessionTicket "<id>-<id>-<id>-<title>-<HEXTICKS>-<b64hmac>",
#        segment 4 is a .NET DateTime.Ticks issue-stamp            -> now
# We cannot re-sign the HMAC blobs (server-side secret) but nothing on this
# replay path verifies signatures - only the client's local freshness checks.
_EPOCH = datetime.datetime(1, 1, 1, tzinfo=datetime.timezone.utc)
def _now():        return datetime.datetime.now(datetime.timezone.utc)
def _iso(dt):      return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond//1000:03d}Z"
def _iso_s(dt):    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
def _net_ticks(dt):return int((dt - _EPOCH).total_seconds() * 10_000_000)
_FUTURE_YEARS = 3650   # ~10 years out

_EXPIRY_RE     = re.compile(rb'("TokenExpiration"\s*:\s*")[^"]*(")')
_LASTLOGIN_RE  = re.compile(rb'("LastLoginTime"\s*:\s*")[^"]*(")')
_ENTITYTOK_RE  = re.compile(rb'("EntityToken"\s*:\s*")([A-Za-z0-9+/=]+)(")')
_SESSTICKET_RE = re.compile(rb'("SessionTicket"\s*:\s*")([^"]+)(")')

def _bump_entity_token(m):
    """Freshen expiry (e) and issue (i/fi) inside a base64 EntityToken blob."""
    try:
        raw = base64.b64decode(m.group(2))
        parts = raw.split(b"|", 2)
        if len(parts) == 3:
            j = json.loads(parts[2])
            now = _now(); fut = now + datetime.timedelta(days=_FUTURE_YEARS)
            if "e" in j:  j["e"]  = _iso_s(fut)
            if "i" in j:  j["i"]  = _iso_s(now)
            if "fi" in j: j["fi"] = _iso_s(now)
            if not os.environ.get("WL_KEEP_CAPTURED"):
                # bind the token's whole identity to the current user so idi (SteamID),
                # ec (entity chain: .../PlayFabId/EntityId/) and ei (EntityId) all agree
                if "idi" in j and CURRENT_STEAMID != CAPTURED_STEAMID:
                    j["idi"] = CURRENT_STEAMID
                if isinstance(j.get("ec"), str):
                    j["ec"] = j["ec"].replace(CAPTURED_PLAYFABID, CURRENT_PLAYFABID).replace(CAPTURED_ENTITYID, CURRENT_ENTITYID)
                if isinstance(j.get("ei"), str):
                    j["ei"] = j["ei"].replace(CAPTURED_ENTITYID, CURRENT_ENTITYID)
            newjson = json.dumps(j, separators=(",", ":")).encode()
            newraw = parts[0] + b"|" + parts[1] + b"|" + newjson
            return m.group(1) + base64.b64encode(newraw) + m.group(3)
    except Exception:
        pass
    return m.group(0)

def _freshen_session_ticket(m):
    """Rewrite the .NET-ticks issue-stamp (segment 4) of a SessionTicket."""
    try:
        segs = m.group(2).decode().split("-")
        if len(segs) >= 6:
            segs[4] = format(_net_ticks(_now()), "X")
            return m.group(1) + ("-".join(segs)).encode() + m.group(3)
    except Exception:
        pass
    return m.group(0)

def refresh_expiries(body: bytes):
    """Return (new_body, count) with every login time-field freshened."""
    try:
        now = _now(); fut = now + datetime.timedelta(days=_FUTURE_YEARS)
        new, n1 = _EXPIRY_RE.subn(rb'\g<1>' + _iso_s(fut).encode() + rb'\g<2>', body)
        new, n2 = _LASTLOGIN_RE.subn(rb'\g<1>' + _iso(now).encode() + rb'\g<2>', new)
        new, n3 = _ENTITYTOK_RE.subn(_bump_entity_token, new)
        new, n4 = _SESSTICKET_RE.subn(_freshen_session_ticket, new)
        return new, n1 + n2 + n3 + n4
    except Exception:
        return body, 0


def strip_cdn_files(body: bytes) -> bytes:
    """GetCdnFileList hands the game an Azure CDN manifest ("files":[...]) whose
    SAS tokens are long expired -- the CDN 403s, so the game dies at the "cdn
    download" boot stage.  Empty the file list (keeping the version) so the game
    treats itself as up to date and boots on its shipped data/param.arc.  Set
    WL_KEEP_CDN to leave the manifest untouched."""
    if os.environ.get("WL_KEEP_CDN"):
        return body
    try:
        j = json.loads(body)
        fr = j.get("data", {}).get("FunctionResult")
        if isinstance(fr, dict) and isinstance(fr.get("Result"), str):
            r = json.loads(fr["Result"])
            if isinstance(r.get("files"), list) and r["files"]:
                r["files"] = []
                fr["Result"] = json.dumps(r, separators=(",", ":"))
                return json.dumps(j, separators=(",", ":")).encode()
    except Exception:
        pass
    return body


def null_checksavedata(body: bytes) -> bytes:
    """Transform the CheckSaveData CloudScript response to probe the client's
    decode branches.  Default = serve the authentic captured result.

    Background: CheckSaveData's Result ({"isFinish_":true,"success_":true,
    "step_":"End"}) is decoded into a SecureValue<enum CheckSaveDataStateType>
    model.  The captured (byte-identical, once-valid) result is REJECTED ->
    API_FORMAT_ERROR code 12 -> "New version available" -> back to title (~67%).

    The shared CloudScript decoder sub_1406495F0 is:
        v4 = sub_140646470(a2);            // extract FunctionResult.Result string
        if (!v4) return sub_14064A0A0(a1); // Result truly ABSENT -> success branch
        ... (*(*a1+48))(a1,v4) parse; on 0 -> sub_1406028E0(...,12,"parse failed")
    Modes (env WL_CSD_MODE), each targeting a different branch:
      authentic (default) : untouched captured Result -> currently code 12
      null                : FunctionResult=null (TESTED: still code 12 -- the
                            extractor does NOT treat null as truly-absent)
      noresult            : FunctionResult={"Status":200} with the Result KEY
                            REMOVED -> makes sub_140646470 return 0 -> hits the
                            `if(!v4)` success branch cleanly (distinct from null)
      nofunc              : remove the FunctionResult key entirely
      emptyobj            : Result = "{}"  (valid empty model)
    """
    mode = os.environ.get("WL_CSD_MODE", "")
    if not mode:               # sidecar file lets us switch modes WITHOUT a restart
        try:
            _mp = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "csd_mode.txt")
            if os.path.exists(_mp):
                with open(_mp, "r", encoding="utf-8") as _f:
                    mode = _f.read().strip()
        except Exception:
            mode = ""
    if not mode and os.environ.get("WL_NULL_CSD"):
        mode = "null"          # back-compat with the old opt-in flag
    if not mode or mode == "authentic":
        return body
    try:
        j = json.loads(body)
        d = j.get("data")
        if not isinstance(d, dict):
            return body
        if mode == "null":
            d["FunctionResult"] = None
            d["FunctionResultSize"] = 0
        elif mode == "noresult":
            d["FunctionResult"] = {"Status": 200}
            d["FunctionResultSize"] = 0
        elif mode == "nofunc":
            d.pop("FunctionResult", None)
            d["FunctionResultSize"] = 0
        elif mode == "emptyobj":
            d["FunctionResult"] = {"Status": 200, "Result": "{}"}
            d["FunctionResultSize"] = 2
        else:
            return body
        return json.dumps(j, separators=(",", ":")).encode()
    except Exception:
        pass
    return body


def _bump_jwt_exp(tok: str) -> str:
    """Re-stamp a JWT's iat/nbf/exp to now/far-future WITHOUT re-signing. Used
    for the Azure-SignalR accessToken from the capture: we ARE the SignalR server
    now, so the signature isn't verified and only a client-side expiry check
    matters."""
    try:
        parts = tok.split(".")
        if len(parts) != 3:
            return tok
        def b64d(s): return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
        def b64e(b): return base64.urlsafe_b64encode(b).rstrip(b"=").decode()
        pl = json.loads(b64d(parts[1]))
        now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        pl["iat"] = now; pl["nbf"] = now - 60; pl["exp"] = now + 365 * 24 * 3600
        parts[1] = b64e(json.dumps(pl, separators=(",", ":")).encode())
        return ".".join(parts)
    except Exception:
        return tok


_VOID = object()   # sentinel: a hub method that completes with no return value

# ---- minimal MessagePack (SignalR hub protocol uses it; msgpack lib absent) --
def _leb_dec(b, i):
    val = 0; shift = 0
    while i < len(b):
        c = b[i]; i += 1
        val |= (c & 0x7F) << shift
        if not (c & 0x80):
            break
        shift += 7
    return val, i

def _leb_enc(n):
    out = bytearray()
    while True:
        c = n & 0x7F; n >>= 7
        if n:
            out.append(c | 0x80)
        else:
            out.append(c); break
    return bytes(out)

def _mp_unpack(b, i=0):
    c = b[i]; i += 1
    if c <= 0x7f: return c, i
    if c >= 0xe0: return c - 0x100, i
    if 0x80 <= c <= 0x8f:
        d = {}
        for _ in range(c & 0x0f):
            k, i = _mp_unpack(b, i); v, i = _mp_unpack(b, i); d[k] = v
        return d, i
    if 0x90 <= c <= 0x9f:
        a = []
        for _ in range(c & 0x0f):
            v, i = _mp_unpack(b, i); a.append(v)
        return a, i
    if 0xa0 <= c <= 0xbf:
        n = c & 0x1f; return b[i:i+n].decode("utf-8", "replace"), i + n
    if c == 0xc0: return None, i
    if c == 0xc2: return False, i
    if c == 0xc3: return True, i
    if c in (0xc4, 0xc5, 0xc6):
        nb = {0xc4: 1, 0xc5: 2, 0xc6: 4}[c]
        n = int.from_bytes(b[i:i+nb], "big"); i += nb; return b[i:i+n], i + n
    if c == 0xca: return struct.unpack(">f", b[i:i+4])[0], i + 4
    if c == 0xcb: return struct.unpack(">d", b[i:i+8])[0], i + 8
    if c in (0xcc, 0xcd, 0xce, 0xcf):
        nb = {0xcc: 1, 0xcd: 2, 0xce: 4, 0xcf: 8}[c]
        return int.from_bytes(b[i:i+nb], "big"), i + nb
    if c in (0xd0, 0xd1, 0xd2, 0xd3):
        nb = {0xd0: 1, 0xd1: 2, 0xd2: 4, 0xd3: 8}[c]
        return int.from_bytes(b[i:i+nb], "big", signed=True), i + nb
    if c in (0xd9, 0xda, 0xdb):
        nb = {0xd9: 1, 0xda: 2, 0xdb: 4}[c]
        n = int.from_bytes(b[i:i+nb], "big"); i += nb
        return b[i:i+n].decode("utf-8", "replace"), i + n
    if c in (0xdc, 0xdd):
        nb = {0xdc: 2, 0xdd: 4}[c]
        n = int.from_bytes(b[i:i+nb], "big"); i += nb
        a = []
        for _ in range(n):
            v, i = _mp_unpack(b, i); a.append(v)
        return a, i
    if c in (0xde, 0xdf):
        nb = {0xde: 2, 0xdf: 4}[c]
        n = int.from_bytes(b[i:i+nb], "big"); i += nb
        d = {}
        for _ in range(n):
            k, i = _mp_unpack(b, i); v, i = _mp_unpack(b, i); d[k] = v
        return d, i
    raise ValueError("mp byte 0x%02x @%d" % (c, i - 1))

def _mp_pack(o):
    if o is None: return b"\xc0"
    if o is True: return b"\xc3"
    if o is False: return b"\xc2"
    if isinstance(o, int):
        if 0 <= o <= 0x7f: return bytes([o])
        if -32 <= o < 0: return bytes([o & 0xff])
        if 0 <= o <= 0xff: return b"\xcc" + bytes([o])
        if 0 <= o <= 0xffff: return b"\xcd" + o.to_bytes(2, "big")
        if 0 <= o <= 0xffffffff: return b"\xce" + o.to_bytes(4, "big")
        return b"\xd3" + (o & ((1 << 64) - 1)).to_bytes(8, "big")
    if isinstance(o, str):
        e = o.encode("utf-8"); n = len(e)
        if n <= 31: return bytes([0xa0 | n]) + e
        if n <= 0xff: return b"\xd9" + bytes([n]) + e
        if n <= 0xffff: return b"\xda" + n.to_bytes(2, "big") + e
        return b"\xdb" + n.to_bytes(4, "big") + e
    if isinstance(o, (bytes, bytearray)):
        o = bytes(o); n = len(o)
        if n <= 0xff: return b"\xc4" + bytes([n]) + o
        if n <= 0xffff: return b"\xc5" + n.to_bytes(2, "big") + o
        return b"\xc6" + n.to_bytes(4, "big") + o
    if isinstance(o, (list, tuple)):
        n = len(o)
        h = bytes([0x90 | n]) if n <= 15 else (b"\xdc" + n.to_bytes(2, "big") if n <= 0xffff else b"\xdd" + n.to_bytes(4, "big"))
        return h + b"".join(_mp_pack(x) for x in o)
    if isinstance(o, dict):
        n = len(o)
        h = bytes([0x80 | n]) if n <= 15 else (b"\xde" + n.to_bytes(2, "big") if n <= 0xffff else b"\xdf" + n.to_bytes(4, "big"))
        return h + b"".join(_mp_pack(k) + _mp_pack(v) for k, v in o.items())
    raise ValueError("mp cannot pack %r" % type(o))


def load_saz(saz_path: str):
    """Parse a .saz into  {key: (status_code, content_type, body_bytes)}."""
    table, order = {}, []
    with zipfile.ZipFile(saz_path) as z:
        names = z.namelist()
        # session ids that have both a client and server file
        ids = sorted({re.match(r"raw/(\d+)_c\.txt", n).group(1)
                      for n in names if re.match(r"raw/\d+_c\.txt", n)})
        for sid in ids:
            try:
                creq = z.read(f"raw/{sid}_c.txt")
                sres = z.read(f"raw/{sid}_s.txt")
            except KeyError:
                continue
            req_start, _, req_body = split_headers_body(creq)
            parts = req_start.split()
            if len(parts) < 2:
                continue
            method, url = parts[0], parts[1]
            if "2377d.playfabapi.com" not in url:
                continue                      # only replay the PlayFab host
            path = url.split("2377d.playfabapi.com", 1)[-1]
            res_start, res_hdrs, res_body = split_headers_body(sres)
            m = re.match(r"HTTP/\d\.\d\s+(\d+)", res_start)
            status = int(m.group(1)) if m else 200
            ctype = res_hdrs.get("content-type", "application/json")
            key = request_key(path, req_body)
            if not os.environ.get("WL_RAW"):
                res_body, nexp = refresh_expiries(res_body)
                res_body = remap_identity(res_body)   # captured account -> current user, everywhere
                if "getcdnfilelist" in key.lower():
                    res_body = strip_cdn_files(res_body)   # skip the dead-CDN download
                if "checksavedata" in key.lower():
                    res_body = null_checksavedata(res_body)  # skip the failing SecureValue parse
                if nexp:
                    load_saz.expiry_rewrites = getattr(load_saz, "expiry_rewrites", 0) + nexp
            if key not in table:
                order.append(key)
            table[key] = (status, ctype, res_body)   # last one wins
    return table, order


# ---------------------------------------------------------------------------
#  HTTP server
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    table = {}

    def log_message(self, *a):        # silence default noisy logging
        pass

    def end_headers(self):
        # PlayFab's WinHTTP transport calls WinHttpQueryHeaders("X-RequestId")
        # on EVERY response and treats a missing header as a fatal error
        # (WinHTTP 12150 = ERROR_WINHTTP_HEADER_NOT_FOUND).  That surfaced in
        # the game as:  Login[PFAB_ERROR][UnknownError] ... "Error querying for
        # X-RequestId response header size: 12150".  The real PlayFab server
        # sends one X-RequestId (32 hex chars) per response -- 431 of them in
        # the capture -- so our replay MUST too, or login fails outright.
        #
        # IMPORTANT: emit it on EVERY response, with NO per-connection guard.
        # The game reuses ONE keep-alive connection for many requests (e.g.
        # LoginWithSteam then GetTitleData on the same socket); a handler
        # instance is per-CONNECTION, so a "send once" flag would put
        # X-RequestId only on the FIRST request of each connection and skip the
        # rest -- and login is frequently a later request on a reused
        # connection, so it would still fail 12150.  end_headers() is called
        # exactly once per response, so unconditionally adding it here yields
        # exactly one X-RequestId per response.
        try:
            self.send_header("X-RequestId", secrets.token_hex(16))
        except Exception:
            pass
        super().end_headers()

    # Compact arrival/completion trace, keyed by client ip:port (= TCP conn), so
    # a request that ARRIVES but whose handler then hangs is still visible (the
    # full _log_txn only records requests we actually answer).  This is what
    # tells us whether the game sends GetTitleData after login, and whether any
    # request stalls (RECV with no matching DONE, or a large RECV->DONE gap).
    RECVLOG = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "..", "backend_recv.log")
    def _trace(self, tag, t0=None):
        now = datetime.datetime.now()
        try:
            ca = f"{self.client_address[0]}:{self.client_address[1]}"
            ts = now.strftime("%H:%M:%S.%f")[:-3]
            extra = f"  (+{(now - t0).total_seconds()*1000:.0f}ms)" if t0 is not None else ""
            alog(Handler.RECVLOG, f"{ts} {tag:4} conn={ca:21} {self.command} {self.path}{extra}\n")
        except Exception:
            pass
        return now

    def _serve(self):
        t0 = self._trace("RECV")
        try:
            self._serve_impl()
        except Exception as e:
            self._trace("ERR", t0)
            raise
        else:
            self._trace("DONE", t0)

    def _serve_impl(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length) if length else b""
        key = request_key(self.path, body)

        # --- deeparc (Plaion) telemetry emulation -------------------------
        #  The game does a synchronous handshake with telemetry.deeparc.net at
        #  login; the live server is the one thing it still talks to that we
        #  don't control.  Answer the handshake locally with a schema-valid
        #  body (sid/turi/topic/whitelist/usc) so it can't stall login, and
        #  200 every subsequent telemetry sync.  Matched by Host header.
        host = (self.headers.get("Host") or "").lower()
        if "deeparc" in host:
            if self.path.rstrip("/").endswith(("handshake", "hs")) or self.command == "GET" \
               or b'"h"' not in body:
                payload = json.dumps({
                    "sid": "00000000-0000-4000-8000-000000000001",
                    "turi": "/v1/telemetry/sync", "topic": "warlander",
                    "whitelist": [], "usc": {}
                }).encode()
            else:
                payload = b'{"result":"ok"}'
            cprint(f"  \033[36m[DEEPARC]\033[0m {self.command} {host}{self.path} -> {len(payload)}b")
            push_event(self.command, "deeparc:" + self.path, "HIT", 200, len(payload))
            self._log_txn(body, 200, payload)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        # --- end deeparc emulation ---------------------------------------

        # --- PlayFab PubSub / Azure SignalR local relay ------------------
        #  The Party layer POSTs /pubsub/negotiate (we rewrite its url to a
        #  local /_pubsub path on the already-redirected 2377d host + re-stamp
        #  the token), then the SignalR client negotiates and opens a PERSISTENT
        #  WebSocket. We terminate that WS here (handshake + keepalive + ack) so
        #  the Lobby invite listener reaches "Listening" and the party phase
        #  completes -- letting the tutorial start.  See backend_signalr.log.
        pl = self.path.lower()
        if pl.startswith("/_pubsub"):
            if (self.headers.get("Upgrade") or "").lower() == "websocket":
                return self._signalr_ws()
            if "negotiate" in pl:
                return self._signalr_negotiate(body)
            self._sig_log(f"OTHER {self.command} {self.path} -> 200")
            self.send_response(200); self.send_header("Content-Length", "0"); self.end_headers()
            return
        if "pubsub/negotiate" in pl:
            return self._pubsub_negotiate(body, key)

        # --- DIAGNOSTIC: force a uniquely-marked error for login, to learn
        #     whether the client parses our body at all.  Enable via env
        #     WL_LOGIN_ERROR=1.  Remove once the login path is understood.
        if os.environ.get("WL_LOGIN_ERROR") and key.endswith("/client/loginwithsteam"):
            payload = json.dumps({
                "code": 400, "status": "BadRequest",
                "error": "InvalidParams", "errorCode": 1000,
                "errorMessage": "CLAUDE_MARKER_9421"
            }).encode()
            cprint(f"  \033[35m[DIAG-ERR]\033[0m {self.command} {key} -> canned 400/InvalidParams")
            push_event(self.command, key, "DIAG", 200, len(payload))
            self.send_response(200)   # X-ReportErrorAsSuccess => transport 200, logical error in body
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        entry = self.table.get(key)
        label = key
        if entry is None:
            # fall back to path-only key (e.g. cloud script we never captured)
            entry = self.table.get(key.split("|", 1)[0])

        if entry is None:
            cprint(f"  \033[33m[MISS]\033[0m {self.command} {label}")
            payload = json.dumps({
                "code": 200, "status": "OK",
                "data": {"FunctionResult": {}, "_replay": "no capture for this call"}
            }).encode()
            push_event(self.command, label, "MISS", 200, len(payload))
            self._log_txn(body, 200, payload)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        status, ctype, out = entry
        # NOTE: token freshening + identity remap are done ONCE at load time
        # (refresh_expiries + remap_identity) so serving stays cheap -- doing a
        # per-request JSON round-trip here added enough CPU under the game's
        # concurrent login burst (GIL) that the game gave up transport-side
        # ("Unable to connect", ~1.2%) unless a proxy (Fiddler) pooled the calls.
        cprint(f"  \033[32m[HIT ]\033[0m {self.command} {label}  -> {status} ({len(out)}b)")
        push_event(self.command, label, "HIT", status, len(out))
        self._log_txn(body, status, out)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(out)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(out)

    do_GET = _serve
    do_POST = _serve
    do_PUT = _serve

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ==== PlayFab PubSub / Azure SignalR local relay =====================
    SIGLOG = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "..", "backend_signalr.log")
    WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def _sig_log(self, msg):
        try:
            ts = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
            alog(Handler.SIGLOG, f"{ts} {msg}\n")
        except Exception:
            pass
        try:
            cprint(f"  \033[35m[SIGNALR]\033[0m {msg}")
        except Exception:
            pass

    def _pubsub_negotiate(self, body, key):
        # Serve the captured PubSub negotiate but REWRITE the SignalR url to a
        # local path on the already-redirected 2377d host, and re-stamp the
        # accessToken exp, so the SignalR client connects back to us.
        ent = self.table.get(key) or self.table.get(key.split("|", 1)[0])
        st, ct, ob = ent if ent else (200, "application/json", b"{}")
        try:
            j = json.loads(ob)
        except Exception:
            j = {}
        tok = j.get("accessToken")
        if isinstance(tok, str) and tok.count(".") == 2:
            j["accessToken"] = _bump_jwt_exp(tok)
        j["url"] = "https://2377d.playfabapi.com/_pubsub/client/?hub=pubsubhub"
        out = json.dumps(j, separators=(",", ":")).encode()
        self._sig_log(f"PUBSUB-NEGOTIATE -> url rewritten + token restamped ({len(out)}b)")
        push_event(self.command, key, "HIT", st, len(out))
        self._log_txn(body, st, out)
        self.send_response(st)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(out)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(out)

    def _signalr_negotiate(self, body):
        cid = secrets.token_hex(16)
        resp = json.dumps({
            "negotiateVersion": 1, "connectionId": cid, "connectionToken": cid,
            "availableTransports": [
                {"transport": "WebSockets", "transferFormats": ["Text", "Binary"]}
            ],
        }).encode()
        self._sig_log(f"SIGNALR-NEGOTIATE {self.path} -> connId={cid}")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(resp)

    def _ws_recv(self):
        r = self.rfile
        h = r.read(2)
        if not h or len(h) < 2:
            return None, None
        b0, b1 = h[0], h[1]
        opcode = b0 & 0x0F
        masked = b1 & 0x80
        ln = b1 & 0x7F
        if ln == 126:
            ln = struct.unpack(">H", r.read(2))[0]
        elif ln == 127:
            ln = struct.unpack(">Q", r.read(8))[0]
        mask = r.read(4) if masked else b""
        data = b""
        while len(data) < ln:
            chunk = r.read(ln - len(data))
            if not chunk:
                break
            data += chunk
        if masked:
            data = bytes(data[i] ^ mask[i % 4] for i in range(len(data)))
        return opcode, data

    def _ws_send(self, opcode, data=b""):
        b0 = 0x80 | opcode
        ln = len(data)
        if ln < 126:
            hdr = struct.pack(">BB", b0, ln)
        elif ln < 65536:
            hdr = struct.pack(">BBH", b0, 126, ln)
        else:
            hdr = struct.pack(">BBQ", b0, 127, ln)
        with self._ws_lock:
            try:
                self.wfile.write(hdr + data)
                self.wfile.flush()
            except Exception:
                pass

    def _signalr_ws(self):
        key = self.headers.get("Sec-WebSocket-Key", "")
        accept = base64.b64encode(
            hashlib.sha1((key + Handler.WS_GUID).encode()).digest()).decode()
        self._sig_log(f"WS-UPGRADE {self.path} key={key}")
        self.wfile.write(("HTTP/1.1 101 Switching Protocols\r\n"
                          "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        self.wfile.flush()
        self.close_connection = True
        self._ws_lock = threading.Lock()
        self._ws_open = True
        threading.Thread(target=self._ws_keepalive, daemon=True).start()
        try:
            self._ws_loop()
        except Exception as e:
            self._sig_log(f"WS-LOOP end: {e!r}")
        finally:
            self._ws_open = False

    def _ws_keepalive(self):
        while getattr(self, "_ws_open", False):
            time.sleep(15)
            if getattr(self, "_ws_open", False) and getattr(self, "_ws_proto", None):
                self._ws_send_msg([6])                  # SignalR ping

    def _ws_send_msg(self, arr):
        """Send one SignalR hub message (a [type, ...] array) in the negotiated
        wire format (messagepack binary frame, or json text frame)."""
        proto = getattr(self, "_ws_proto", "json")
        if proto == "messagepack":
            payload = _mp_pack(arr)
            self._ws_send(0x2, _leb_enc(len(payload)) + payload)
        else:
            t = arr[0] if arr else 0
            if t == 6:
                obj = {"type": 6}
            elif t == 3:
                obj = {"type": 3, "invocationId": arr[2], "result": arr[4] if len(arr) > 4 else None}
            else:
                obj = {"type": t}
            self._ws_send(0x1, json.dumps(obj).encode() + b"\x1e")

    def _ws_loop(self):
        handshook = False
        while True:
            op, data = self._ws_recv()
            if op is None:
                self._sig_log("WS closed by peer")
                break
            if op == 0x8:
                self._sig_log("WS CLOSE frame")
                self._ws_send(0x8)
                break
            if op == 0x9:
                self._ws_send(0xA, data)
                continue
            if op == 0xA:
                continue
            if not handshook:
                # handshake is ALWAYS JSON text ending with \x1e (even for msgpack)
                head, sep, rest = data.partition(b"\x1e")
                try:
                    hp = json.loads(head.decode("utf-8", "replace"))
                except Exception:
                    hp = {}
                self._ws_proto = hp.get("protocol", "json")
                self._sig_log(f"WS handshake req={hp} -> proto={self._ws_proto}")
                self._ws_send(0x1, b"{}\x1e")           # handshake success
                handshook = True
                if rest:                                # trailing msgs in same frame
                    self._ws_handle_frame(rest)
                continue
            self._ws_handle_frame(data)

    def _ws_handle_frame(self, data):
        if getattr(self, "_ws_proto", "json") == "messagepack":
            i = 0
            while i < len(data):
                try:
                    ln, i = _leb_dec(data, i)
                    msg, _ = _mp_unpack(data[i:i + ln], 0)
                    i += ln
                except Exception as e:
                    self._sig_log(f"WS mp-parse err {e!r} rest={data[i:].hex()}")
                    break
                self._ws_handle_msg(msg)
        else:
            for m in data.decode("utf-8", "replace").split("\x1e"):
                if not m:
                    continue
                try:
                    self._ws_handle_msg(json.loads(m))
                except Exception:
                    self._sig_log(f"WS json-parse: {m!r}")

    def _pubsub_result(self, target, args):
        """Result for a blocking PubSub hub invocation. Per PlayFabMultiplayerWin
        .dll the client parses StartOrRecoverSession's result as the PubSub
        CONNECTION ID (a string) and adds it to later /Lobby/Subscribe* bodies;
        an empty/object result made that parse throw -> the client closed.
        EndSession / FlushSessionId complete with no value."""
        if target == "StartOrRecoverSession":
            # Result object the SDK parses: connectionId (added to later
            # /Lobby/Subscribe* bodies) + recoveredTopics (empty for a NEW
            # session). Field names come straight from PlayFabMultiplayerWin.dll.
            sid = getattr(self, "_pubsub_sid", None) or secrets.token_hex(16)
            self._pubsub_sid = sid
            return {"connectionId": sid, "recoveredTopics": []}
        return _VOID

    def _ws_handle_msg(self, msg):
        # JSON messages arrive as dicts; normalise to the array shape [type, ...]
        if isinstance(msg, dict):
            t = msg.get("type")
            if t == 6:
                self._ws_send_msg([6]); return
            if t == 1:
                inv = msg.get("invocationId"); tgt = msg.get("target")
                self._sig_log(f"WS INVOKE(json) target={tgt!r} inv={inv!r} args={msg.get('arguments')!r}")
                if inv is not None:
                    self._ws_send_msg([3, {}, inv, 3, {}])
                return
            self._sig_log(f"WS msg(json) type={t}: {msg!r}"); return
        if not isinstance(msg, list) or not msg:
            self._sig_log(f"WS msg(other): {msg!r}"); return
        t = msg[0]
        if t == 6:                                       # ping
            self._ws_send_msg([6]); return
        if t == 1:                                       # invocation
            inv = msg[2] if len(msg) > 2 else None
            tgt = msg[3] if len(msg) > 3 else None
            args = msg[4] if len(msg) > 4 else None
            self._sig_log(f"WS INVOKE target={tgt!r} inv={inv!r} args={args!r}")
            if inv:                                       # blocking -> completion
                res = self._pubsub_result(tgt, args)
                if res is _VOID:
                    self._ws_send_msg([3, {}, inv, 2])            # void
                else:
                    self._ws_send_msg([3, {}, inv, 3, res])       # non-void result
                self._sig_log(f"  -> completed {tgt} result={res!r}")
            return
        if t == 5:                                       # StreamItem
            self._sig_log(f"WS stream item: {msg!r}"); return
        if t == 7:                                        # Close
            self._sig_log(f"WS SignalR CLOSE: {msg!r}"); return
        self._sig_log(f"WS msg type={t}: {msg!r}")

    # Full request/response transaction log, so the direct-HTTPS path can be
    # inspected headlessly (Fiddler is not in the loop for the hosts method).
    LOGPATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "..", "backend_capture.log")
    def _log_txn(self, req_body, status, resp_body):
        try:
            hdrs = "".join(f"{k}: {v}\n" for k, v in self.headers.items())
            ts = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
            rec = f"\n################ {self.command} {self.path}  {ts} ################\n"
            rec += "--- request headers ---\n" + hdrs
            rb = req_body.decode("utf-8", "replace") if req_body else ""
            if rb:
                rec += "--- request body ---\n" + rb + "\n"
            rec += f"<<< RESPONSE {status}\n--- response body ---\n"
            rec += resp_body.decode("utf-8", "replace") + "\n"
            rec += "################ END ################\n"
            alog(Handler.LOGPATH, rec)   # queued -> background writer (never inline I/O)
        except Exception:
            pass


# ---------------------------------------------------------------------------
#  Optional live GUI (Tkinter): a window that lists every API call in real
#  time, colour-coded HIT / MISS.  The HTTP server runs on a background thread
#  so Tkinter can own the main thread (Tk is not thread-safe).
# ---------------------------------------------------------------------------
def run_gui(srv, subtitle):
    import tkinter as tk
    from tkinter import ttk

    threading.Thread(target=srv.serve_forever, daemon=True).start()

    BG, PANEL, FG, DIM = "#0d1117", "#161b22", "#e6edf3", "#8b949e"
    root = tk.Tk()
    root.title("Warlander Backend — Live API Calls")
    root.configure(bg=BG)
    root.geometry("1000x620")

    hdr = tk.Frame(root, bg=BG); hdr.pack(fill="x", padx=12, pady=(10, 2))
    tk.Label(hdr, text="Warlander local PlayFab backend", bg=BG, fg=FG,
             font=("Segoe UI", 13, "bold")).pack(anchor="w")
    tk.Label(hdr, text=subtitle, bg=BG, fg=DIM, font=("Segoe UI", 9)).pack(anchor="w")

    style = ttk.Style()
    try: style.theme_use("clam")
    except Exception: pass
    style.configure("Treeview", background=PANEL, foreground=FG,
                    fieldbackground=PANEL, rowheight=22, font=("Consolas", 10),
                    borderwidth=0)
    style.configure("Treeview.Heading", background="#21262d", foreground=FG,
                    font=("Segoe UI", 9, "bold"))
    style.map("Treeview", background=[("selected", "#264f78")])

    mid = tk.Frame(root, bg=BG); mid.pack(fill="both", expand=True, padx=12, pady=6)
    cols = ("time", "method", "endpoint", "result", "status", "bytes")
    tree = ttk.Treeview(mid, columns=cols, show="headings")
    for c, txt, w, anc in (("time", "Time", 95, "w"), ("method", "Method", 60, "center"),
                           ("endpoint", "Endpoint / CloudScript FunctionName", 540, "w"),
                           ("result", "Result", 70, "center"), ("status", "HTTP", 55, "center"),
                           ("bytes", "Bytes", 75, "e")):
        tree.heading(c, text=txt); tree.column(c, width=w, anchor=anc)
    tree.tag_configure("HIT",  background="#0f2e17", foreground="#6ee787")
    tree.tag_configure("MISS", background="#3a2a00", foreground="#f0c674")
    tree.tag_configure("DIAG", background="#3a0f14", foreground="#ff7b72")
    vsb = ttk.Scrollbar(mid, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=vsb.set)
    tree.pack(side="left", fill="both", expand=True)
    vsb.pack(side="left", fill="y")

    bar = tk.Frame(root, bg=BG); bar.pack(fill="x", padx=12, pady=(0, 10))
    stat = tk.StringVar(value="waiting for the game to connect…")
    tk.Label(bar, textvariable=stat, bg=BG, fg=DIM, font=("Consolas", 10)).pack(side="left")
    autoscroll = tk.BooleanVar(value=True)
    tk.Checkbutton(bar, text="auto-scroll", variable=autoscroll, bg=BG, fg=DIM,
                   selectcolor=PANEL, activebackground=BG, activeforeground=FG,
                   font=("Segoe UI", 9)).pack(side="right")
    def clear():
        tree.delete(*tree.get_children())
        counts.update(total=0, HIT=0, MISS=0, DIAG=0); stat.set("cleared")
    tk.Button(bar, text="Clear", command=clear, bg="#21262d", fg=FG,
              activebackground="#30363d", activeforeground=FG, relief="flat",
              font=("Segoe UI", 9)).pack(side="right", padx=8)

    counts = {"total": 0, "HIT": 0, "MISS": 0, "DIAG": 0}
    def pretty(key):
        if "|" in key:
            _p, fn = key.split("|", 1)
            return "CloudScript › " + fn
        return key
    def drain():
        added = 0
        while True:
            try: ev = EVENTS.get_nowait()
            except queue.Empty: break
            counts["total"] += 1
            counts[ev["result"]] = counts.get(ev["result"], 0) + 1
            tree.insert("", "end", tags=(ev["result"],),
                        values=(ev["ts"], ev["method"], pretty(ev["key"]),
                                ev["result"], ev["status"], f'{ev["size"]:,}'))
            added += 1
        if added:
            kids = tree.get_children()
            if len(kids) > 600:
                for k in kids[:len(kids) - 600]: tree.delete(k)
            if autoscroll.get():
                kids = tree.get_children()
                if kids: tree.see(kids[-1])
            stat.set(f"total {counts['total']}    HIT {counts['HIT']}    "
                     f"MISS {counts['MISS']}    DIAG {counts['DIAG']}")
        root.after(120, drain)
    root.after(120, drain)
    root.mainloop()


def main():
    ap = argparse.ArgumentParser(description="Replay a Warlander PlayFab .saz capture")
    ap.add_argument("saz", nargs="?", default=DEFAULT_SAZ, help="path to .saz file")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=None,
                    help="listen port (default 443 with --https, else 8099)")
    ap.add_argument("--https", action="store_true",
                    help="serve TLS, for the hosts-file redirect where the game "
                         "connects to https://2377d.playfabapi.com on 443")
    ap.add_argument("--certfile", default=os.path.join(CERT_DIR, "cert.pem"))
    ap.add_argument("--keyfile",  default=os.path.join(CERT_DIR, "key.pem"))
    ap.add_argument("--gui", action="store_true",
                    help="show a live window listing every API call (HIT/MISS)")
    args = ap.parse_args()

    if not os.path.isfile(args.saz):
        print(f"[!] SAZ not found: {args.saz}")
        sys.exit(1)

    port   = args.port if args.port else (443 if args.https else 8099)
    scheme = "https" if args.https else "http"

    if args.https:
        for f in (args.certfile, args.keyfile):
            if not os.path.isfile(f):
                print(f"[!] TLS file missing: {f}\n    Generate it (see FIDDLER_SETUP / HOSTS_SETUP).")
                sys.exit(1)

    print(f"[*] Loading {args.saz} ...")
    table, order = load_saz(args.saz)
    Handler.table = table
    print(f"[+] Indexed {len(table)} unique PlayFab endpoints/functions.")
    _nrw = getattr(load_saz, "expiry_rewrites", 0)
    if _nrw:
        print(f"[+] Freshened {_nrw} login time-field(s) (expiry/issue/ticket/lastlogin)")
    print(f"[+] Listening on {scheme}://{args.host}:{port}")
    if args.https:
        print(f"    TLS cert: {args.certfile}")
        print( "    (hosts must map 2377d.playfabapi.com -> 127.0.0.1, and the cert"
               " must be trusted)\n")
    else:
        print( "    (redirect target for Fiddler / the proxy)\n")

    # When --host is "::"/"dual", bind a dual-stack socket so BOTH IPv4 (127.0.0.1)
    # and IPv6 (::1) loopback resolve here -- the hosts file may map the name to
    # either family and Windows often prefers the IPv6 (AAAA) record.
    # request_queue_size = the listen() backlog.  The stdlib default is 5, which
    # the game's login burst (handshake + telemetry + login + retries, several
    # near-simultaneous TLS connects) overflows -> the OS refuses the extra
    # connects and the game reports "Unable to connect" (PFAB_ERROR).  Raise it
    # so bursts queue instead of failing.  daemon_threads so handler threads
    # never hold up shutdown.
    # _Base: bigger accept backlog + PER-CONNECTION TLS.  A TLS-wrapped LISTENING
    # socket makes every handshake run serially inside the single accept loop; under
    # the game's burst of per-call connections the queued ones wait too long, the
    # game times out and RESETs them (WinError 10054) -> "Unable to connect"
    # (PFAB_ERROR).  Instead we accept the raw socket and wrap it with
    # do_handshake_on_connect=False, so the handshake runs lazily on first read in
    # each connection's OWN thread -> handshakes happen concurrently.
    class _Base:
        request_queue_size = 256
        daemon_threads = True
        ssl_ctx = None
        def get_request(self):
            sock, addr = self.socket.accept()
            if self.ssl_ctx is not None:
                sock = self.ssl_ctx.wrap_socket(sock, server_side=True,
                                                do_handshake_on_connect=False)
            return sock, addr

    if args.host in ("::", "dual", "*"):
        class _DualStack(_Base, ThreadingHTTPServer):
            address_family = socket.AF_INET6
            def server_bind(self):
                try:
                    self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                except (AttributeError, OSError):
                    pass
                super().server_bind()
        srv = _DualStack(("::", port), Handler)
    else:
        class _Threaded(_Base, ThreadingHTTPServer):
            pass
        srv = _Threaded((args.host, port), Handler)
    if args.https:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(args.certfile, args.keyfile)
        srv.ssl_ctx = ctx   # per-connection wrap (see _Base.get_request); do NOT wrap the listen socket

    if args.gui:
        sub = f"{scheme}://{args.host}:{port}   •   {len(table)} endpoints indexed" \
              + ("   •   RAW passthrough" if os.environ.get("WL_RAW") else "")
        try:
            run_gui(srv, sub)
            return
        except Exception as e:
            print(f"[!] GUI unavailable ({e}); running headless.")

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[*] Bye.")


if __name__ == "__main__":
    main()
