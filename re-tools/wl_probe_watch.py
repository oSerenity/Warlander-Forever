"""Probe watcher: wait for boot, then report (1) patch state at 0x602F75,
(2) the 3 control futures' status, (3) the backend recv-log request sequence
since the most recent boot -- new endpoints AFTER the save-data CloudScript
calls mean the game advanced past the anti-tamper wall."""
import ctypes as C, ctypes.wintypes as W, struct, sys, time, re, os
IMAGE_BASE=0x140000000; EXE="warlander.exe"
RECV=r"C:\Users\owner\Documents\My games\warlander\tools\proxy\backend_recv.log"
VTABLES={"LoginApiQuery":0x14157F200,"GetCdnFileListApiQuery":0x14157DE40,"CheckSaveDataApiQuery":0x14157DBA0}
PATCH_RVA=0x602F75; PATCH_NEW=bytes([0x3C,0x02,0x0F,0x93,0xC0]); PATCH_OLD=bytes([0x3C,0x03,0x0F,0x94,0xC0])
k32=C.WinDLL("kernel32",use_last_error=True); k32.OpenProcess.restype=W.HANDLE
MEM_COMMIT=0x1000; MEM_PRIVATE=0x20000; PAGE_GUARD=0x100; PROT_OK={0x02,0x04,0x20,0x40}
STAT={0:"uninit",1:"PENDING",2:"FAILED",3:"SUCCESS"}
class PE(C.Structure):
    _fields_=[("dwSize",W.DWORD),("cntUsage",W.DWORD),("th32ProcessID",W.DWORD),("th32DefaultHeapID",C.POINTER(C.c_ulong)),
        ("th32ModuleID",W.DWORD),("cntThreads",W.DWORD),("th32ParentProcessID",W.DWORD),("pcPriClassBase",C.c_long),
        ("dwFlags",W.DWORD),("szExeFile",C.c_char*260)]
class ME(C.Structure):
    _fields_=[("dwSize",W.DWORD),("th32ModuleID",W.DWORD),("th32ProcessID",W.DWORD),("GlblcntUsage",W.DWORD),
        ("ProccntUsage",W.DWORD),("modBaseAddr",C.POINTER(C.c_byte)),("modBaseSize",W.DWORD),("hModule",W.HMODULE),
        ("szModule",C.c_char*256),("szExePath",C.c_char*260)]
class MBI(C.Structure):
    _fields_=[("BaseAddress",C.c_void_p),("AllocationBase",C.c_void_p),("AllocationProtect",W.DWORD),("__a",W.DWORD),
        ("RegionSize",C.c_size_t),("State",W.DWORD),("Protect",W.DWORD),("Type",W.DWORD)]
def pid_of(n):
    s=k32.CreateToolhelp32Snapshot(0x2,0); pe=PE(); pe.dwSize=C.sizeof(pe); r=None
    if k32.Process32First(s,C.byref(pe)):
        while True:
            if pe.szExeFile.decode(errors='ignore').lower()==n.lower(): r=pe.th32ProcessID; break
            if not k32.Process32Next(s,C.byref(pe)): break
    k32.CloseHandle(s); return r
def base_of(pid,n):
    s=k32.CreateToolhelp32Snapshot(0x8|0x10,pid); me=ME(); me.dwSize=C.sizeof(me); b=None
    if k32.Module32First(s,C.byref(me)):
        while True:
            if me.szModule.decode(errors='ignore').lower()==n.lower(): b=C.cast(me.modBaseAddr,C.c_void_p).value; break
            if not k32.Module32Next(s,C.byref(me)): break
    k32.CloseHandle(s); return b
def scan(h,slide,rd):
    pats={n:struct.pack("<Q",va+slide) for n,va in VTABLES.items()}; hits={n:[] for n in VTABLES}
    addr=0; mbi=MBI()
    while addr<0x7FFFFFFFFFFF:
        if not k32.VirtualQueryEx(h,C.c_void_p(addr),C.byref(mbi),C.sizeof(mbi)): break
        b=mbi.BaseAddress or 0; sz=mbi.RegionSize or 0
        if sz==0: break
        if mbi.State==MEM_COMMIT and mbi.Type==MEM_PRIVATE and (mbi.Protect&0xFF) in PROT_OK and not (mbi.Protect&PAGE_GUARD):
            off=0
            while off<sz:
                chunk=min(4*1024*1024,sz-off); data=rd(b+off,chunk)
                if data:
                    for n,pat in pats.items():
                        i=data.find(pat)
                        while i!=-1: hits[n].append(b+off+i); i=data.find(pat,i+8)
                off+=chunk
        addr=b+sz
    return hits
def main():
    time.sleep(int(sys.argv[1]) if len(sys.argv)>1 else 110)
    pid=pid_of(EXE)
    if not pid: print("game not running at probe time (crashed/exited?)"); return 1
    base=base_of(pid,EXE); slide=base-IMAGE_BASE
    h=k32.OpenProcess(0x0010|0x0400,False,pid)
    def rd(a,n):
        buf=(C.c_char*n)(); g=C.c_size_t(0)
        return buf.raw[:g.value] if k32.ReadProcessMemory(h,C.c_void_p(a),buf,n,C.byref(g)) else None
    def cstr(x):
        if not x: return ""
        z=x.find(b"\0"); return (x[:z] if z>=0 else x).decode("utf-8","replace")
    print("PID=%d base=0x%X"%(pid,base))
    pb=rd(IMAGE_BASE+PATCH_RVA+slide,5)
    print("PATCH @0x%X: %s  -> %s"%(IMAGE_BASE+PATCH_RVA,
        " ".join("%02x"%c for c in pb) if pb else "<?>",
        "PATCHED(status>=2 ok)" if pb==PATCH_NEW else ("original" if pb==PATCH_OLD else "UNKNOWN")))
    hits=scan(h,slide,rd)
    for n in VTABLES:
        print("=== %s : %d ==="%(n,len(hits[n])))
        for obj in hits[n]:
            st=rd(obj+8,1); code=rd(obj+9,1); sv=st[0] if st else -1
            m=cstr(rd(obj+84,200))
            print("  @0x%X status=%d(%s) code=%s%s"%(obj,sv,STAT.get(sv,"?"),code[0] if code else "?",("  msg="+repr(m)) if m else ""))
    k32.CloseHandle(h)
    # recv-log: sequence since the most recent LoginWithSteam
    try:
        with open(RECV,"r",encoding="utf-8",errors="replace") as f: lines=f.readlines()
        idx=[i for i,l in enumerate(lines) if "LoginWithSteam" in l]
        seg=lines[idx[-1]:] if idx else lines[-60:]
        print("\n--- recv sequence since last LoginWithSteam (%d lines) ---"%len(seg))
        seen=[]
        for l in seg:
            m=re.search(r"(RECV|DONE).*?(POST|GET)\s+(\S+)",l)
            if m and m.group(1)=="RECV":
                ep=m.group(3).split("?")[0]
                seen.append(ep)
        # ordered distinct with counts
        from collections import Counter,OrderedDict
        c=Counter(seen); od=OrderedDict()
        for ep in seen:
            if ep not in od: od[ep]=c[ep]
        for ep,ct in od.items(): print("   %3dx  %s"%(ct,ep))
        print("--- last 12 raw recv/done lines ---")
        for l in seg[-24:]:
            m=re.search(r"^(\d\d:\d\d:\d\d\.\d+)\s+(RECV|DONE).*?(POST|GET)\s+(\S+)",l.strip())
            if m: print("   %s %s %s"%(m.group(1),m.group(2),m.group(4).split("?")[0]))
    except Exception as e:
        print("recv-log read error:",repr(e))
    return 0
sys.exit(main())
