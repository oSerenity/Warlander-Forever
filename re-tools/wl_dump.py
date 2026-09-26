"""Dump N bytes at a module RVA from live warlander.exe.  Usage:
  py wl_dump.py 0x602F70 64   [0x602F40 ...]"""
import ctypes as C, ctypes.wintypes as W, sys
IMAGE_BASE=0x140000000; EXE="warlander.exe"
k32=C.WinDLL("kernel32",use_last_error=True)
k32.OpenProcess.restype=W.HANDLE
class PE(C.Structure):
    _fields_=[("dwSize",W.DWORD),("cntUsage",W.DWORD),("th32ProcessID",W.DWORD),
        ("th32DefaultHeapID",C.POINTER(C.c_ulong)),("th32ModuleID",W.DWORD),
        ("cntThreads",W.DWORD),("th32ParentProcessID",W.DWORD),("pcPriClassBase",C.c_long),
        ("dwFlags",W.DWORD),("szExeFile",C.c_char*260)]
class ME(C.Structure):
    _fields_=[("dwSize",W.DWORD),("th32ModuleID",W.DWORD),("th32ProcessID",W.DWORD),
        ("GlblcntUsage",W.DWORD),("ProccntUsage",W.DWORD),("modBaseAddr",C.POINTER(C.c_byte)),
        ("modBaseSize",W.DWORD),("hModule",W.HMODULE),("szModule",C.c_char*256),("szExePath",C.c_char*260)]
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
pid=pid_of(EXE); base=base_of(pid,EXE); slide=base-IMAGE_BASE
h=k32.OpenProcess(0x0010|0x0400,False,pid)
print("PID=%d base=0x%X slide=0x%X"%(pid,base,slide))
args=sys.argv[1:]
i=0
while i<len(args):
    rva=int(args[i],16); n=int(args[i+1]) if i+1<len(args) and not args[i+1].startswith("0x") else 64
    if i+1<len(args) and not args[i+1].startswith("0x"): i+=2
    else: i+=1
    va=IMAGE_BASE+rva+slide
    buf=(C.c_char*n)(); g=C.c_size_t(0)
    ok=k32.ReadProcessMemory(h,C.c_void_p(va),buf,n,C.byref(g))
    data=buf.raw[:g.value] if ok else b""
    print("\n@RVA 0x%X (VA 0x%X) %d bytes:"%(rva,va,len(data)))
    for off in range(0,len(data),16):
        chunk=data[off:off+16]
        print("  +%02x: %s"%(off," ".join("%02x"%c for c in chunk)))
k32.CloseHandle(h)
