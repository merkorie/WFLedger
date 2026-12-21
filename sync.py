"""Inventory sync, ported from Cephalon Kronos (MIT, (c) 2026 glowseeker; src-tauri/src/memory_scan.rs).

How it works, same as Kronos: find Warframe.x64.exe, read (never write) its private memory looking for the
"?accountId=...&nonce=..." string the game builds for its own API calls, then ask Warframe's mobile API for
your inventory with it. The token stays in memory only: it is not logged, saved, or passed on a command line.
"""
import ctypes, ctypes.wintypes as W, json, os, subprocess, time

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "data", "inventory.json")
CHUNK, OVERLAP = 65536, 256
NEEDLE, NONCE, SESSION = b"?accountId=", b"&nonce=", b"&sessionId="

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.OpenProcess.restype = W.HANDLE
k32.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
k32.ReadProcessMemory.argtypes = [W.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
k32.VirtualQueryEx.argtypes = [W.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
k32.VirtualQueryEx.restype = ctypes.c_size_t
k32.CloseHandle.argtypes = [W.HANDLE]

class MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", W.DWORD), ("RegionSize", ctypes.c_size_t),
                ("State", W.DWORD), ("Protect", W.DWORD), ("Type", W.DWORD)]

MEM_COMMIT, MEM_PRIVATE = 0x1000, 0x20000
READABLE = 0x02 | 0x04 | 0x20 | 0x40            # READONLY | READWRITE | EXECUTE_READ | EXECUTE_READWRITE
_cached = [None]                                 # (start, end) of the region where the token was last found
_tok = {"auth": None, "pid": None}               # the token itself, in this process's memory only (never written to disk or logged), reused until the game restarts or the server rejects it

class BadAuth(Exception):
    """The server didn't accept the token (expired nonce, or a stale copy left in freed memory)."""

def warframe_pid():
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Warframe.x64.exe", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True).stdout
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) > 1 and parts[0].strip('"').lower() == "warframe.x64.exe": return int(parts[1])
    return None

def _regions(h):
    addr = 0
    while True:
        m = MBI()
        if not k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(m), ctypes.sizeof(m)) or not m.RegionSize: return
        if m.State == MEM_COMMIT and m.Type == MEM_PRIVATE and m.Protect & READABLE:
            yield addr, addr + m.RegionSize
        addr += m.RegionSize

def _chunk(buf, skip=()):
    """Pull '?accountId=<24 hex>&nonce=<alnum>[&sessionId=<hex>]' out of a buffer (same rules as Kronos). Strings in skip were already rejected."""
    i = buf.find(NEEDLE)
    while i != -1:
        a0 = i + len(NEEDLE); a1 = a0 + 24
        acct = buf[a0:a1]
        if len(acct) == 24 and all(c in b"0123456789abcdefABCDEF" for c in acct):
            n = buf.find(NONCE, a1)
            if n != -1:
                n0 = n + len(NONCE); n1 = n0
                while n1 < len(buf) and chr(buf[n1]).isalnum() and buf[n1] < 128: n1 += 1
                if n1 > n0:
                    auth = b"?accountId=" + acct + b"&nonce=" + buf[n0:n1]
                    s = buf.find(SESSION, n1, n1 + 200)
                    if s != -1:
                        s0 = s + len(SESSION); s1 = s0
                        while s1 < len(buf) and buf[s1:s1 + 1] in [bytes([c]) for c in b"0123456789abcdefABCDEF"]: s1 += 1
                        if s1 > s0: auth += SESSION + buf[s0:s1]
                    if auth.decode("ascii") not in skip: return auth.decode("ascii")
        i = buf.find(NEEDLE, i + 1)
    return None

def _scan_region(h, start, end, skip=()):
    buf = (ctypes.c_char * CHUNK)(); off = 0; total = end - start
    while off < total:
        want = min(total - off, CHUNK); got = ctypes.c_size_t(0)
        if not k32.ReadProcessMemory(h, ctypes.c_void_p(start + off), buf, want, ctypes.byref(got)) or not got.value: return None
        r = _chunk(bytes(buf[:got.value]), skip)
        if r: return r
        if got.value < CHUNK: return None
        off += CHUNK - OVERLAP
    return None

def scan_auth(pid, skip=(), full=True):
    """full=False only looks in the region where the token was last found (about a tenth of a second); full=True reads all private memory (about 6 s)."""
    h = k32.OpenProcess(0x0400 | 0x0010, False, pid)        # QUERY_INFORMATION | VM_READ (read-only)
    if not h: return None
    try:
        if _cached[0]:
            r = _scan_region(h, *_cached[0], skip)
            if r: return r
        if not full: return None
        for s, e in _regions(h):
            r = _scan_region(h, s, e, skip)
            if r: _cached[0] = (s, e); return r
        return None
    finally:
        k32.CloseHandle(h)

def fetch_inventory(auth):
    # curl.exe: Python's Windows cert lookup fails on some Let's Encrypt chains. URL goes via stdin so the
    # token never appears in the process list.
    p = subprocess.run(["curl.exe", "-sS", "--max-time", "30", "-K", "-"], input=f'url = "https://mobile.warframe.com/api/inventory.php{auth}"\n',
                       capture_output=True, text=True, encoding="utf-8")
    if p.returncode: raise RuntimeError("couldn't reach Warframe's servers")
    try: d = json.loads(p.stdout)
    except ValueError: raise BadAuth("Warframe's server didn't accept the saved session")
    if not isinstance(d, dict) or len(d) < 5: raise BadAuth("Warframe returned an empty inventory (log in fully first)")
    return p.stdout

def _save(body):
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    open(OUT + ".tmp", "w", encoding="utf-8").write(body); os.replace(OUT + ".tmp", OUT)
    return {"ok": True, "message": "Inventory synced.", "time": time.time()}

def sync(full=True):
    """Returns {'ok', 'message'}. Never includes the token.
    Reuses the token found earlier this game session; scans memory only when there isn't one (or the server rejected it).
    full=False (the automatic checks) never does the slow whole-memory scan, so it can't hitch the game; it returns 'waiting': True instead."""
    pid = warframe_pid()
    if not pid: _tok.update(auth=None, pid=None); return {"ok": False, "message": "Warframe isn't running."}
    if _tok["pid"] != pid: _tok.update(auth=None, pid=pid); _cached[0] = None          # the game restarted: the old session is gone
    if _tok["auth"]:
        try: return _save(fetch_inventory(_tok["auth"]))
        except BadAuth: _tok["auth"] = None                                              # expired: look for a fresh one below
        except Exception as e: return {"ok": False, "message": str(e)}
    rejected = set()
    for _ in range(3):
        auth = scan_auth(pid, rejected, full)
        if not auth: break
        try: body = fetch_inventory(auth)
        except BadAuth as e: rejected.add(auth); last = str(e); continue                # a stale copy: keep looking
        except Exception as e: return {"ok": False, "message": str(e)}
        _tok["auth"] = auth
        return _save(body)
    if rejected: return {"ok": False, "message": last}
    if not full: return {"ok": False, "waiting": True, "message": "Waiting for Warframe to talk to its server (then the session can be picked up)."}
    return {"ok": False, "message": "Couldn't find your session in Warframe's memory yet. Get the game to talk to the "
                                    "server (go to a dojo or relay, open the market or your Orbiter), wait a few seconds, then try again."}

if __name__ == "__main__":
    print(sync())
