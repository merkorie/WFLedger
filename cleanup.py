"""Find and stop leftover Tenno Ledger processes: old servers / app instances still holding the port, and orphaned OCR helpers.

From the app (Settings > Clean up leftovers) it spares the running app itself, its own OCR helper and its window.
From a terminal it stops everything that belongs to this folder, including the app window:

    python cleanup.py            list what would be stopped
    python cleanup.py --kill     stop it

Only processes whose command line points at this folder are touched (and never Warframe or anything else).
"""
import json, os, subprocess, sys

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
    for p in procs:
        if not mine(p) or p["ProcessId"] == os.getpid(): continue
        cmd = (p.get("CommandLine") or "").lower(); name = p["Name"].lower()
        if me is not None and (p["ProcessId"] == me or descends(p, me)): continue                 # the running app and everything it started
        if name in ("python.exe", "pythonw.exe", "py.exe") and ("app.pyw" in cmd or "server.py" in cmd): what = "Tenno Ledger server"
        elif name == "powershell.exe" and "ocr.ps1" in cmd: what = "screen reader helper"
        elif name in ("msedge.exe", "chrome.exe") and ".app-profile" in cmd and me is None: what = "app window"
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
