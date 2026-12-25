"""Updates the app from the public GitHub repo each time it starts (app.pyw). Your data, settings, login and rules.toml are kept.
A git checkout is never touched (use git pull there). To switch updating off, make an empty file named no-update in this folder."""
import io, os, socket, subprocess, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = "merkorie/WFLedger"
SHA_URL = f"https://api.github.com/repos/{REPO}/commits/main"
ZIP_URL = f"https://github.com/{REPO}/archive/{{}}.zip"
KEEP = {"rules.toml"}                 # you edit these: only written if missing
PRIVATE = ("data/", "logs/", "settings.json", "token.dat", ".app-profile/")

def _get(url, seconds, *extra):
    # curl.exe, like the rest of the app: Python's Windows certificate lookup fails on some chains
    return subprocess.run(["curl.exe", "-sSfL", "--max-time", str(seconds), *extra, url], capture_output=True, check=True).stdout

def _running(port):
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0

def _apply(body, here):
    z = zipfile.ZipFile(io.BytesIO(body))
    files = {}
    for n in z.namelist():
        rel = n.split("/", 1)[-1]                       # GitHub wraps everything in one top folder
        if not rel or n.endswith("/"): continue
        if ".." in rel.split("/") or ":" in rel or rel.startswith(("/", "\\")): raise ValueError("unsafe path " + n)
        if rel.startswith(PRIVATE) or rel in KEEP and os.path.exists(os.path.join(here, rel)): continue
        files[rel] = z.read(n)
    if "server.py" not in files: raise ValueError("download doesn't look like Tenno Ledger")
    for rel, data in files.items():                     # a broken push must not replace a working copy
        if rel.endswith((".py", ".pyw")): compile(data, rel, "exec")
    for rel, data in files.items():
        path = os.path.join(here, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".new", "wb") as f: f.write(data)
        os.replace(path + ".new", path)

def update(port=8765, here=HERE):
    """Never raises: if anything goes wrong the app starts with the version it already has."""
    try:
        if os.path.exists(os.path.join(here, ".git")) or os.path.exists(os.path.join(here, "no-update")): return
        if _running(port): print(f"Update skipped: the app is already running (port {port} is in use)"); return
        stamp = os.path.join(here, "data", "version.txt")
        sha = _get(SHA_URL, 8, "-H", "Accept: application/vnd.github.sha").decode().strip()
        if len(sha) != 40 or not all(c in "0123456789abcdef" for c in sha): raise ValueError("no version from GitHub")
        if os.path.exists(stamp) and open(stamp).read() == sha: return
        _apply(_get(ZIP_URL.format(sha), 60), here)
        os.makedirs(os.path.dirname(stamp), exist_ok=True)
        with open(stamp, "w") as f: f.write(sha)        # last, so a half-finished update is redone next start
        print("Updated to", sha[:7])
    except Exception as e:
        print("Update skipped:", str(e)[:200])
