"""Tenno Ledger desktop launcher: starts the local server and shows it in its own app window.
Closing the window stops the server. Log: app.log (no console window, since this is a .pyw)."""
import os, subprocess, sys, threading, time, urllib.request, webbrowser, traceback
from http.server import ThreadingHTTPServer

# Every helper program the app runs (curl, tasklist, PowerShell) starts hidden, so no console windows flash up.
_popen_init = subprocess.Popen.__init__
def _hidden_init(self, *args, **kw):
    kw["creationflags"] = kw.get("creationflags", 0) | 0x08000000      # CREATE_NO_WINDOW
    if (kw.get("text") or kw.get("universal_newlines")) and not kw.get("encoding"): kw["encoding"] = "utf-8"; kw.setdefault("errors", "replace")
    _popen_init(self, *args, **kw)
subprocess.Popen.__init__ = _hidden_init

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE); sys.path.insert(0, HERE)
os.environ["PYTHONUTF8"] = "1"
LOG = open(os.path.join(HERE, "app.log"), "a", encoding="utf-8", buffering=1)
sys.stdout = sys.stderr = LOG

def find_browser():
    for p in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Google\Chrome\Application\chrome.exe",
              r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"):
        if os.path.exists(p): return p

def main():
    import updater                                              # before server, so new code is what gets loaded
    updater.update(int(os.environ.get("WFL_PORT", 8765)))
    import server
    wfm_items = server.wfm.items_cached
    server.LOG.info("Tenno Ledger started (desktop app)")
    url = f"http://127.0.0.1:{server.PORT}"
    srv = None
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", server.PORT), server.H)
    except OSError:
        print("port busy - assuming Tenno Ledger is already running; opening a window only")
    if srv:
        server.load_saved_token()
        if (server.gamedata.age_days() or 99) > 7: threading.Thread(target=server.run_gamedata, daemon=True).start()
        threading.Thread(target=server.price_worker, daemon=True).start()
        threading.Thread(target=server.auto_sync_loop, daemon=True).start()
        threading.Thread(target=server.auto_inv_loop, daemon=True).start()
        threading.Thread(target=server.notify_loop, daemon=True).start()
        threading.Thread(target=server.autolist_loop, daemon=True).start()
        threading.Thread(target=server.trades_loop, daemon=True).start()
        import fissure, overlay
        threading.Thread(target=fissure.watch, args=(wfm_items, server.fissure_price, server.LOG), daemon=True).start()
        threading.Thread(target=overlay.run, args=(fissure.STATE, lambda: server.get_settings().get("fissure_overlay", True)), daemon=True).start()
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        for _ in range(50):                                   # wait until it answers
            try: urllib.request.urlopen(url, timeout=1).close(); break
            except Exception: time.sleep(0.1)
    exe = find_browser()
    if not exe:
        print("no Edge/Chrome found; opening default browser (close this app from Task Manager)")
        webbrowser.open(url)
        if srv: threading.Event().wait()
        return
    if srv: threading.Thread(target=server.watchdog, args=(srv,), daemon=True).start()
    # own profile folder => its own browser process, which lives exactly as long as the window
    prof = os.path.join(HERE, ".app-profile")
    subprocess.Popen([exe, f"--app={url}", f"--user-data-dir={prof}", "--window-size=1280,860",
                      "--no-first-run", "--no-default-browser-check"],
                     env={k: v for k, v in os.environ.items() if k != "WFM_JWT"})       # the browser never needs your market token
    # Don't wait on the browser (it may hand off to an already-open window and exit at once).
    # The watchdog in server.py ends this process when the page closes.
    if srv: threading.Event().wait()

try: main()
except Exception:
    traceback.print_exc()
    try:
        import server; server.LOG.exception("The desktop app crashed")
    except Exception: pass
