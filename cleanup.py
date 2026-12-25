"""Find and stop leftover Tenno Ledger processes: old servers / app instances still holding the port, and orphaned OCR helpers.

From the app (Settings > Clean up leftovers) it spares the running app itself, whatever launched it, its OCR helper and its window.
From a terminal it stops everything that belongs to this folder, including the app window:

    python cleanup.py            list what would be stopped
    python cleanup.py --kill     stop it

Only processes running files from this folder are touched (and never Warframe or anything else).
"""
import ctypes, json, os, re, subprocess, sys
from ctypes import wintypes as W

HERE = os.path.dirname(os.path.abspath(__file__))
_H = HERE.lower()
NO_WINDOW = 0x08000000

def _processes():
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe' OR Name='py.exe' OR Name='powershell.exe' OR Name='msedge.exe' OR Name='chrome.exe'\" | "
          "Select-Object ProcessId, ParentProcessId, Name, CommandLine | ConvertTo-Json -Compress")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW).stdout.strip()
    if not out: return []
    d = json.loads(out)
    return d if isinstance(d, list) else [d]

def _cwd(pid):
    """Working folder of a running process, "" if Windows won't say. Needed because "python server.py" names no folder."""
    k, nt = ctypes.WinDLL("kernel32"), ctypes.WinDLL("ntdll")
    k.OpenProcess.restype = W.HANDLE
    k.ReadProcessMemory.argtypes = [W.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
    k.CloseHandle.argtypes = [W.HANDLE]
    nt.NtQueryInformationProcess.argtypes = [W.HANDLE, ctypes.c_int, ctypes.c_void_p, W.ULONG, ctypes.c_void_p]
    h = k.OpenProcess(0x0410, False, pid)                       # query + read memory
    if not h: return ""
    def read(addr, n):
        buf = ctypes.create_string_buffer(n)
        if not k.ReadProcessMemory(h, addr, buf, n, None): raise OSError("unreadable process")
        return buf.raw
    def num(addr, n=8): return int.from_bytes(read(addr, n), "little")
    try:
        info = (ctypes.c_void_p * 6)()                          # PROCESS_BASIC_INFORMATION, [1] = PEB
        if nt.NtQueryInformationProcess(h, 0, info, ctypes.sizeof(info), None): return ""
        params = num(info[1] + 0x20)                            # 64-bit layout: PEB -> ProcessParameters -> CurrentDirectory
        return read(num(params + 0x40), num(params + 0x38, 2)).decode("utf-16-le")
    except OSError: return ""
    finally: k.CloseHandle(h)

def _runs_our_app(p):
    """Is this Python running server.py / app.pyw from this folder? The path may be relative to the process's own folder."""
    for quoted, bare in re.findall(r'"([^"]*)"|([^\s"]+)', p.get("CommandLine") or ""):
        arg = quoted or bare
        if os.path.basename(arg).lower() not in ("server.py", "app.pyw"): continue
        if not os.path.isabs(arg):
            cwd = _cwd(p["ProcessId"])
            if not cwd: continue
            arg = os.path.join(cwd, arg)
        if os.path.normcase(os.path.abspath(arg)).startswith(os.path.normcase(HERE) + os.sep): return True
    return False

def find(me=None):
    """Leftovers as [{pid, what, name}]. me = pid of the running app to spare (with its helpers and window); None = everything (terminal use)."""
    procs = _processes(); by_pid = {p["ProcessId"]: p for p in procs}; found = []
    def mine(p): return _H in (p.get("CommandLine") or "").lower().replace("/", "\\")
    def descends(p, root):
        seen = set()
        while p and p["ProcessId"] not in seen:
            if p["ProcessId"] == root: return True
            seen.add(p["ProcessId"]); p = by_pid.get(p["ParentProcessId"])
        return False
    spare, p = set(), by_pid.get(me)                            # the app and what launched it (py.exe, a venv's python):
    while p and p["ProcessId"] not in spare:                    # stopping a launcher would take the app down with it
        spare.add(p["ProcessId"]); p = by_pid.get(p["ParentProcessId"])
    for p in procs:
        if p["ProcessId"] == os.getpid() or p["ProcessId"] in spare or descends(p, me): continue
        cmd = (p.get("CommandLine") or "").lower(); name = p["Name"].lower()
        if name in ("python.exe", "pythonw.exe", "py.exe") and _runs_our_app(p): what = "Tenno Ledger server"
        elif name == "powershell.exe" and "ocr.ps1" in cmd and mine(p): what = "screen reader helper"
        elif name in ("msedge.exe", "chrome.exe") and ".app-profile" in cmd and me is None and mine(p): what = "app window"
        else: continue
        found.append({"pid": p["ProcessId"], "what": what, "name": p["Name"]})
    return found

def kill(items):
    done = []
    for x in items:
        r = subprocess.run(["taskkill", "/PID", str(x["pid"]), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)
        if r.returncode == 0: done.append(x)
    return done

if __name__ == "__main__":
    items = find(None)
    if not items: print("Nothing left over."); sys.exit(0)
    for x in items: print(f'{x["pid"]:>7}  {x["name"]:<14} {x["what"]}')
    if "--kill" in sys.argv: print(f"Stopped {len(kill(items))} of {len(items)}.")
    else: print("Run again with --kill to stop them.")
