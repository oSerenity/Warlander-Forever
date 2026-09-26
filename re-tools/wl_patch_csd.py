"""In-memory sidestep patch for Warlander's save-data stage anti-tamper wall.
Patches the SHARED is-success predicate sub_140602F70 (RVA 0x602F70) so a query
that resolved to API_FORMAT_ERROR (status byte +8 == 2) still counts as success,
letting the boot orchestrator sub_140AF8F10 advance the whole save-data stage
(CheckSaveData -> ConsumeEntitle -> CheckGolding -> CleanInventory) WITHOUT
populating the anti-tamper SecureValue model. Control-flow only; the query object
is fully constructed with guard-valid defaults, so nothing new is dereferenced.

  orig @0x602F70:  3C 03            cmp al,3
                   0F 94 C0         setz al          (success iff status==3)
  new  @0x602F70:  3C 02            cmp al,2
                   0F 93 C0         setae al         (success iff status>=2)

Usage (py = C:\\Program Files\\Python314\\python.exe):
  py wl_patch_csd.py            # VERIFY only: read + compare, no write
  py wl_patch_csd.py --write    # verify original, apply, verify readback
  py wl_patch_csd.py --loop     # keep applying every 2s (survives page reload); Ctrl-C to stop
  py wl_patch_csd.py --restore  # write the ORIGINAL bytes back
"""
import ctypes as C, ctypes.wintypes as W, sys, time
IMAGE_BASE=0x140000000
EXE="warlander.exe"
# (name, rva, original bytes, patched bytes)
PATCHES=[
    # (1) CheckSaveData/save-data stage sidestep: is-success predicate sub_140602F70 body
    # movzx eax,[rcx+8]; nop; cmp al,3; setz al; ret. cmp/setz at entry+5 = RVA 0x602F75.
    ("csd_success_predicate_sub_140602F70+5", 0x602F75,
     bytes([0x3C,0x03,0x0F,0x94,0xC0]),   # cmp al,3 ; setz  al  -> success iff status==3
     bytes([0x3C,0x02,0x0F,0x93,0xC0])),  # cmp al,2 ; setae al  -> success iff status>=2
    # (2) PlayFab Party boot gate in driver sub_140AFC2E0 @0xAFCBC2:
    # cmp byte[r14],0 ; jnz proceed(->menu) ; else abort(->title loop). Force always-proceed.
    ("party_gate_sub_140AFC2E0_0xAFCBC2", 0xAFCBC2,
     bytes([0x75,0x17]),                  # jnz  short 0x140AFCBDB  (proceed only if *a3!=0)
     bytes([0xEB,0x17])),                 # jmp  short 0x140AFCBDB  (ALWAYS proceed to menu)
    # (3) OPTIONAL modal suppressor sub_14083A400 @0x83A400 -> `mov rax,rcx ; ret` stub.
    # ORIG bytes unknown until read from the LIVE (decrypted) image; add after a live dump.
    # ("party_modal_suppress_sub_14083A400", 0x83A400, bytes([...orig4...]), bytes([0x48,0x89,0xC8,0xC3])),
]
PAGE_EXECUTE_READWRITE=0x40
k32=C.WinDLL("kernel32",use_last_error=True)
k32.OpenProcess.restype=W.HANDLE; k32.OpenProcess.argtypes=[W.DWORD,W.BOOL,W.DWORD]
k32.ReadProcessMemory.argtypes=[W.HANDLE,C.c_void_p,C.c_void_p,C.c_size_t,C.POINTER(C.c_size_t)]
k32.WriteProcessMemory.argtypes=[W.HANDLE,C.c_void_p,C.c_void_p,C.c_size_t,C.POINTER(C.c_size_t)]
k32.VirtualProtectEx.argtypes=[W.HANDLE,C.c_void_p,C.c_size_t,W.DWORD,C.POINTER(W.DWORD)]
k32.FlushInstructionCache.argtypes=[W.HANDLE,C.c_void_p,C.c_size_t]
class PE(C.Structure):
    _fields_=[("dwSize",W.DWORD),("cntUsage",W.DWORD),("th32ProcessID",W.DWORD),
        ("th32DefaultHeapID",C.POINTER(C.c_ulong)),("th32ModuleID",W.DWORD),
        ("cntThreads",W.DWORD),("th32ParentProcessID",W.DWORD),("pcPriClassBase",C.c_long),
        ("dwFlags",W.DWORD),("szExeFile",C.c_char*260)]
class ME(C.Structure):
    _fields_=[("dwSize",W.DWORD),("th32ModuleID",W.DWORD),("th32ProcessID",W.DWORD),
        ("GlblcntUsage",W.DWORD),("ProccntUsage",W.DWORD),("modBaseAddr",C.POINTER(C.c_byte)),
        ("modBaseSize",W.DWORD),("hModule",W.HMODULE),("szModule",C.c_char*256),("szExePath",C.c_char*260)]
def pid_of(name):
    s=k32.CreateToolhelp32Snapshot(0x2,0); pe=PE(); pe.dwSize=C.sizeof(pe); r=None
    if k32.Process32First(s,C.byref(pe)):
        while True:
            if pe.szExeFile.decode(errors="ignore").lower()==name.lower(): r=pe.th32ProcessID; break
            if not k32.Process32Next(s,C.byref(pe)): break
    k32.CloseHandle(s); return r
def base_of(pid,name):
    s=k32.CreateToolhelp32Snapshot(0x8|0x10,pid); me=ME(); me.dwSize=C.sizeof(me); b=None
    if k32.Module32First(s,C.byref(me)):
        while True:
            if me.szModule.decode(errors="ignore").lower()==name.lower(): b=C.cast(me.modBaseAddr,C.c_void_p).value; break
            if not k32.Module32Next(s,C.byref(me)): break
    k32.CloseHandle(s); return b
def rd(h,a,n):
    buf=(C.c_char*n)(); g=C.c_size_t(0)
    ok=k32.ReadProcessMemory(h,C.c_void_p(a),buf,n,C.byref(g))
    return buf.raw[:g.value] if ok else None
def wr(h,a,data):
    old=W.DWORD(0)
    if not k32.VirtualProtectEx(h,C.c_void_p(a),len(data),PAGE_EXECUTE_READWRITE,C.byref(old)):
        return False,"VirtualProtectEx failed %d"%C.get_last_error()
    g=C.c_size_t(0)
    ok=k32.WriteProcessMemory(h,C.c_void_p(a),data,len(data),C.byref(g))
    err=C.get_last_error()
    k32.FlushInstructionCache(h,C.c_void_p(a),len(data))
    restore=W.DWORD(0)
    k32.VirtualProtectEx(h,C.c_void_p(a),len(data),old,C.byref(restore))
    return (ok and g.value==len(data)),("wrote %d/%d err=%d"%(g.value,len(data),err))
def hx(b): return " ".join("%02x"%c for c in b) if b else "<read failed>"
def apply(mode):
    pid=pid_of(EXE)
    if not pid: return 2,"warlander.exe not running"
    base=base_of(pid,EXE)
    if not base: return 2,"no module base"
    slide=base-IMAGE_BASE
    h=k32.OpenProcess(0x0008|0x0010|0x0020|0x0400,False,pid)  # VM_OP|VM_READ|VM_WRITE|QUERY
    if not h: return 2,"OpenProcess failed %d"%C.get_last_error()
    lines=["PID=%d base=0x%X slide=0x%X"%(pid,base,slide)]
    allok=True
    for name,rva,orig,new in PATCHES:
        va=IMAGE_BASE+rva+slide
        cur=rd(h,va,len(orig))
        want = orig if mode=="restore" else new
        tag  = orig if mode!="restore" else new  # what "already-correct source state" looks like
        lines.append("[%s] @0x%X"%(name,va))
        lines.append("   cur : %s"%hx(cur))
        lines.append("   orig: %s   new: %s"%(hx(orig),hx(new)))
        if cur is None:
            lines.append("   -> code page not present/readable yet"); allok=False; continue
        if cur==want:
            lines.append("   -> already %s"%("ORIGINAL" if mode=="restore" else "PATCHED")); continue
        if mode=="verify":
            lines.append("   -> MATCHES original" if cur==orig else "   -> !! does NOT match expected original")
            allok = allok and (cur==orig)
            continue
        # write path (write or restore or loop)
        if mode!="restore" and cur!=orig:
            lines.append("   -> !! current != expected original; refusing to write (addr/version mismatch)")
            allok=False; continue
        ok,msg=wr(h,va,want)
        rb=rd(h,va,len(want))
        lines.append("   -> write %s (%s); readback: %s %s"%("OK" if ok else "FAIL",msg,hx(rb),
                      "== target" if rb==want else "!! != target"))
        allok = allok and ok and rb==want
    k32.CloseHandle(h)
    return (0 if allok else 1),"\n".join(lines)
def main():
    args=set(sys.argv[1:])
    if "--loop" in args:
        print("[loop] applying every 2s; Ctrl-C to stop",flush=True)
        last=None
        while True:
            rc,out=apply("write")
            if out!=last: print(out,flush=True); last=out
            time.sleep(2)
    mode = "restore" if "--restore" in args else ("write" if "--write" in args else "verify")
    rc,out=apply(mode)
    print(out); print("### %s rc=%d ###"%(mode.upper(),rc))
    return rc
sys.exit(main())
