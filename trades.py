"""Trade tracker: reads Warframe's own log (EE.log, plain text on disk) for completed trades.

The log records, for every trade you accept: who you traded with, what you gave, what you received, and whether
"The trade was successful!" followed. Nothing is read from the screen and nothing touches the game's memory."""
import json, os, re, time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
LOGS = [os.path.join(os.environ.get("LOCALAPPDATA", ""), "Warframe", n) for n in ("EE.prev.log", "EE.log")]
STORE = os.path.join(HERE, "data", "trades.jsonl")
META = os.path.join(HERE, "data", "trades_meta.json")

ACCEPT = re.compile(r"(\d+\.\d+) Script \[Info\]: Dialog\.lua: Dialog::CreateOkCancel\(description=Are you sure you want to accept this trade\? "
                    r"You are offering:\n(.*?)\n\nand will receive from (.+?) the following:\n(.*?), title=", re.S)
SUCCESS = re.compile(r"(\d+\.\d+) Script \[Info\]: Dialog\.lua: Dialog::CreateOk\(description=The trade was successful!")
START = re.compile(r"Current time: .*?\[UTC: \w+ (\w+ +\d+ [\d:]+ \d{4})\]")
RANK = re.compile(r"\((?:[A-Z]+ )?RANK (\d+)\)")
SUB = re.compile(r"\((INTACT|EXCEPTIONAL|FLAWLESS|RADIANT)\)", re.I)

GLYPH = re.compile(r"[\ue000-\uf8ff]")
def norm(s): return GLYPH.sub("", s).strip()      # the game appends private-use icon characters to names

def parse_items(block):
    out = []
    for line in block.split("\n"):
        line = line.strip()
        if not line: continue
        qty = 1; m = re.search(r"\s+x\s*(\d+)\s*$", line)
        if m: qty = int(m.group(1)); line = line[:m.start()].strip()
        stars = len(re.findall(r"[\ue000-\uf8ff]", line)); line = re.sub(r"[\ue000-\uf8ff]", "", line).strip()   # arcane rank stars
        rank = RANK.search(line); sub = SUB.search(line)
        name = re.sub(r"\s*\([^)]*\)\s*$", "", line).strip()
        out.append({"name": name, "qty": qty, "rank": int(rank.group(1)) if rank else (stars or None), "sub": sub.group(1).lower() if sub else None})
    return out

def parse(text):
    """Trades found in one log file's text: [{t, partner, gave, got, ok}]."""
    m = START.search(text)
    if not m: return []
    base = datetime.strptime(m.group(1).replace("  ", " "), "%b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc).timestamp()
    acc = list(ACCEPT.finditer(text)); ok_at = [float(x.group(1)) for x in SUCCESS.finditer(text)]
    out = []
    for i, a in enumerate(acc):
        t0 = float(a.group(1)); nxt = float(acc[i + 1].group(1)) if i + 1 < len(acc) else float("inf")
        ok = any(t0 <= s <= min(nxt, t0 + 90) for s in ok_at)
        out.append({"t": round(base + t0), "partner": norm(a.group(3)), "gave": parse_items(a.group(2)), "got": parse_items(a.group(4)), "ok": ok})
    return out

def read_all():
    seen, out = set(), []
    for p in LOGS:
        try: text = open(p, encoding="utf-8", errors="replace").read()
        except OSError: continue
        for t in parse(text):
            k = f'{t["t"]}|{t["partner"]}'
            if k not in seen: seen.add(k); out.append({**t, "id": k})
    return out

def load():
    try: rows = [json.loads(l) for l in open(STORE, encoding="utf-8").read().splitlines() if l.strip()]
    except OSError: return []
    for r in rows: r["partner"] = norm(r["partner"]); r["id"] = norm(r["id"])
    return rows

def refresh():
    """Add trades not stored yet; returns the newly found ones."""
    have = {t["id"] for t in load()}; new = [t for t in read_all() if t["id"] not in have and t["ok"]]
    if new:
        os.makedirs(os.path.dirname(STORE), exist_ok=True)
        with open(STORE, "a", encoding="utf-8") as f:
            for t in sorted(new, key=lambda x: x["t"]): f.write(json.dumps(t) + "\n")
    return new

def meta():
    try: m = json.load(open(META, encoding="utf-8"))
    except (OSError, ValueError): m = {"handled": [], "repped": []}
    m["handled"] = [norm(x) for x in m["handled"]]; m["repped"] = [norm(x) for x in m["repped"]]
    return m

def save_meta(m): json.dump(m, open(META, "w", encoding="utf-8"))

def plat(items): return sum(i["qty"] for i in items if i["name"].lower() == "platinum")
