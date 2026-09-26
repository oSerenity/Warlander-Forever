"""Scan the live game for CheckSaveData / GetCdnFileList / Login *ApiQuery objects
and dump each one's status byte (+8) and error message strings (+84/+340/+596).
The failed one's message tells us EXACTLY why CheckSaveData raises API_FORMAT_ERROR
(same technique that surfaced the login 'X-RequestId 12150' message)."""
import ctypes as C, ctypes.wintypes as W, struct, sys
IMAGE_BASE=0x140000000
VTABLES={
    "LoginApiQuery":        0x14157F200,
    "CheckSaveDataApiQuery": 0x14157DBA0,
    "GetCdnFileListApiQuery":0x14157DE40,
}
EXE="warlander.exe"
k32=C.WinDLL("kernel32",use_last_error=True)
MEM_COMMIT=0x1000; PAGE_GUARD=0x100
READABLE={0x02,0x04,0x20,0x40,0x08,0x80}
class PE(C.Structure):
    _fields_=[("dwSize",W.DWORD),("cntUsage",W.DWORD),("th32ProcessID",W.DWORD),
        ("th32DefaultHeapID",C.POINTER(C.c_ulong)),("th32ModuleID",W.DWORD),
        ("cntThreads",W.DWORD),("th32ParentProcessID",W.DWORD),("pcPriClassBase",C.c_long),
        ("dwFlags",W.DWORD),("szExeFile",C.c_char*260)]
class ME(C.Structure):
    _fields_=[("dwSize",W.DWORD),("th32ModuleID",W.DWORD),("th32ProcessID",W.DWORD),
        ("GlblcntUsage",W.DWORD),("ProccntUsage",W.DWORD),("modBaseAddr",C.POINTER(C.c_byte)),
        ("modBaseSize",W.DWORD),("hModule",W.HMODULE),("szModule",C.c_char*256),("szExePath",C.c_char*260)]
class MBI(C.Structure):
    _fields_=[("BaseAddress",C.c_void_p),("AllocationBase",C.c_void_p),("AllocationProtect",W.DWORD),
        ("__a",W.DWORD),("RegionSize",C.c_size_t),("State",W.DWORD),("Protect",W.DWORD),("Type",W.DWORD)]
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
def main():
    pid=pid_of(EXE)
    if not pid: print("warlander.exe not running"); return 2
    base=base_of(pid,EXE); slide=base-IMAGE_BASE
    h=k32.OpenProcess(0x10|0x400,False,pid)
    print("PID=%d base=0x%X"%(pid,base))
    pats={n:struct.pack("<Q",va+slide) for n,va in VTABLES.items()}
    STAT={0:"uninit",1:"PENDING",2:"FAILED",3:"SUCCESS"}
    def rd(a,n):
        buf=(C.c_char*n)(); g=C.c_size_t(0)
        return buf.raw[:g.value] if k32.ReadProcessMemory(h,C.c_void_p(a),buf,n,C.byref(g)) else None
    def cstr(b):
        if not b: return ""
        z=b.find(b"\0"); return (b[:z] if z>=0 else b).decode("utf-8","replace")
    hits={n:[] for n in VTABLES}
    addr=0; mbi=MBI()
    while addr<0x7FFFFFFFFFFF:
        if not k32.VirtualQueryEx(h,C.c_void_p(addr),C.byref(mbi),C.sizeof(mbi)): break
        b=mbi.BaseAddress or 0; sz=mbi.RegionSize or 0
        if sz==0: break
        if mbi.State==MEM_COMMIT and (mbi.Protect&0xFF) in READABLE and not (mbi.Protect&PAGE_GUARD):
            off=0
            while off<sz:
                chunk=min(4*1024*1024,sz-off); data=rd(b+off,chunk)
                if data:
                    for n,pat in pats.items():
                        i=data.find(pat)
                        while i!=-1:
                            obj=b+off+i; st=rd(obj+8,1)
                            if st is not None and st[0] in (0,1,2,3):
                                hits[n].append((obj,st[0]))
                            i=data.find(pat,i+8)
                off+=chunk
        addr=b+sz
    for n in VTABLES:
        lst=hits[n]
        print("\n=== %s : %d objects ==="%(n,len(lst)))
        # show failed ones first with messages
        for obj,stv in sorted(lst,key=lambda x:-x[1])[:6]:
            m84=cstr(rd(obj+84,256)); m340=cstr(rd(obj+340,256)); m596=cstr(rd(obj+596,256))
            code=rd(obj+9,1)
            print("  @0x%X status=%d(%s) code=%s"%(obj,stv,STAT.get(stv),code[0] if code else "?"))
            if m84 or m340 or m596:
                print("     +84 :",repr(m84));
                if m340: print("     +340:",repr(m340))
                if m596: print("     +596:",repr(m596))
    k32.CloseHandle(h); return 0
sys.exit(main())
