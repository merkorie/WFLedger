"""Void fissure reward helper.

Warframe's own log (EE.log) says when the reward screen opens, which item YOU got, and when it closes.
It never says what your squad got, so at the moment the screen opens we read just that screen with
Windows' built-in OCR (ocr.ps1), match the text to known Prime part names, and price each one.
Nothing is injected into the game and nothing is sent anywhere except public warframe.market price lookups.
"""
import difflib, json, os, queue, re, subprocess, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
LOGS = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Warframe", "EE.log")
HIST = os.path.join(HERE, "data", "fissure.jsonl")
STATE = {"state": "idle", "items": [], "best": None, "mine": None, "t": 0, "msg": "", "id": 0}

def norm(s): return re.sub(r"[^a-z0-9]+", " ", re.sub(r"[-]", "", s).lower()).strip()

class _Ocr:
    """One PowerShell process kept running, so each read costs milliseconds instead of a second and a half of start-up."""
    def __init__(self): self.p = None; self.lock = threading.Lock(); self.q = None
    def _start(self):
        self.p = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", os.path.join(HERE, "ocr.ps1"), "-Serve"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", bufsize=1,
                                  creationflags=0x08000000)
        self.q = queue.Queue()
        threading.Thread(target=lambda p=self.p, q=self.q: [q.put(l) for l in p.stdout], daemon=True).start()
    def warm(self):
        with self.lock:
            if not self.p or self.p.poll() is not None: self._start()
    def read(self, image=None, timeout=20, band=None):
        with self.lock:
            if not self.p or self.p.poll() is not None: self._start()
            try:
                while not self.q.empty(): self.q.get_nowait()
                self.p.stdin.write((image or "") + ("|" + ",".join(str(int(v)) for v in band) if band else "") + "\n"); self.p.stdin.flush()
                line = self.q.get(timeout=timeout)
            except Exception:
                try: self.p.kill()
                except Exception: pass
                self.p = None; raise
            return json.loads(line, strict=False) if line.startswith("{") else {}   # strict=False: OCR text can hold control characters, which used to drop the whole read

OCR = _Ocr()
EMPTY = {"lines": [], "width": 0, "height": 0, "origin_x": 0, "origin_y": 0, "front": True}

OVERLAY = {"rect": None}        # (left, top, right, bottom) of our own overlay in screen pixels, set by overlay.py

def run_ocr(image=None, band=None):
    """band=(y0, y1, scale[, x0, x1]): read only that strip of the window, zoomed (positions come back in whole-window pixels)."""
    try: r = OCR.read(image, band=band)
    except Exception: r = {}
    r = {**EMPTY, **r}
    box = OVERLAY["rect"]
    if box:                         # never read our own overlay's text back as if it were a reward card
        ox, oy = r["origin_x"], r["origin_y"]
        r["lines"] = [l for l in r["lines"] if not (box[0] <= ox + l["x"] + l["w"] / 2 <= box[2] and box[1] <= oy + l["y"] + l["h"] / 2 <= box[3])]
    return r

def candidates(items):
    """Names that can appear on a reward card: Prime parts, Forma, Kuva."""
    c = {norm(i["i18n"]["en"]["name"]): i for i in items if re.search(r"\bprime\b", i["i18n"]["en"]["name"].lower())}
    for n in ("Forma Blueprint", "Forma"):                     # not tradable, so not on the market: shown without a price
        c.setdefault(norm(n), {"slug": None, "i18n": {"en": {"name": n}}, "untradable": True})
    return c

def match(lines, cands, cutoff=0.88):
    """Match OCR lines (alone, or joined with the line under them) to item names. Returns [{item, x, y}] left to right."""
    L = sorted(lines, key=lambda l: (l["y"], l["x"])); used = set(); found = []
    names = list(cands)
    def below(a, b): return 0 < b["y"] - a["y"] < a["h"] * 2.4 and abs(b["x"] - a["x"]) < max(140, a["w"])
    options = []
    for i, a in enumerate(L):
        options.append(([i], norm(a["text"])))
        for j, b in enumerate(L):
            if j != i and below(a, b):
                options.append(([i, j], norm(a["text"] + " " + b["text"])))
                for k, c in enumerate(L):
                    if k not in (i, j) and below(b, c) and abs(c["x"] - a["x"]) < 200: options.append(([i, j, k], norm(a["text"] + " " + b["text"] + " " + c["text"])))
    scored = []
    for idx, t in options:
        if len(t) < 5: continue
        m = difflib.get_close_matches(t, names, n=1, cutoff=cutoff)
        if m: scored.append((difflib.SequenceMatcher(None, t, m[0]).ratio() + 0.01 * len(idx), idx, m[0]))
    for sc, idx, name in sorted(scored, key=lambda s: -s[0]):
        if any(i in used for i in idx): continue
        used.update(idx); a = L[idx[0]]
        found.append({"item": cands[name], "x": a["x"], "y": a["y"], "lines": [L[i] for i in idx]})
    return sorted(found, key=lambda f: f["x"])

def scrap_groups(lines, found):
    """Name-row text that isn't part of a matched card, grouped by column: [[line, ...], ...], and the row's y."""
    if not found: return [], 0
    used = {id(l) for f in found for l in f["lines"]}; ys = sorted(f["y"] for f in found); y0 = ys[len(ys) // 2]
    left = sorted((l for l in lines if id(l) not in used and y0 - 70 < l["y"] < y0 + 90 and all(abs(l["x"] - f["x"]) > 120 for f in found)), key=lambda l: l["x"])
    groups = []
    for l in left:
        if groups and l["x"] - groups[-1][-1]["x"] < 220: groups[-1].append(l)
        else: groups.append([l])
    return groups, y0

def zoom_scraps(lines, found, ocr_image=None):
    """Zoom in on each column that has scraps of text but no matched card, and return the extra lines read there."""
    groups, y0 = scrap_groups(lines, found); extra = []
    for g in groups[:3]:
        r = run_ocr(ocr_image, band=(y0 - 60, y0 + 100, 3, min(l["x"] for l in g) - 160, max(l["x"] + l["w"] for l in g) + 160)); extra += r["lines"]
    return extra

def fragments(lines, cands, found):
    """A card whose name sits over bright artwork may only read as scraps ('Gyre', 'assis', 'Blueprint'). Score each item name by how many scraps it
    contains; take one only if it has a rare word matching exactly, at least 2 scraps fit, and it beats every other name. Otherwise leave the card out."""
    groups, y0 = scrap_groups(lines, found)
    words = {n: set(n.split()) for n in cands}; df = {}
    for ws in words.values():
        for w in ws: df[w] = df.get(w, 0) + 1
    out = []
    for g in groups:
        toks = {t for l in g for t in norm(l["text"]).split() if len(t) >= 3}
        if len(toks) < 2: continue
        def fits(t, ws): return t in ws or (len(t) >= 4 and any(w.endswith(t) for w in ws))
        scored = sorted(((sum(fits(t, ws) for t in toks), n) for n, ws in words.items() if any(t in ws and df.get(t, 99) <= 10 for t in toks)), reverse=True)
        if scored and scored[0][0] >= 2 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
            out.append({"item": cands[scored[0][1]], "x": min(l["x"] for l in g), "y": y0, "lines": g})
    return out

def read_screen(items, image=None):
    r = run_ocr(image)
    return match(r["lines"], candidates(items)), r

def mine_item(path, items):
    by_ref = {i["gameRef"]: i for i in items if i.get("gameRef")}
    return by_ref.get(path.replace("/StoreItems", "", 1))

def pick_best(rows):
    priced = [r for r in rows if r.get("plat") is not None]
    if not priced: return None
    return max(range(len(rows)), key=lambda i: rows[i].get("plat") if rows[i].get("plat") is not None else -1)

_CACHE = {}; _INFLIGHT = {}; _CL = threading.Lock()

def price_of(slug, price_fn, ttl=600):
    """Price for a slug, remembered for ttl seconds, and asked for only once even if several callers want it at the same moment."""
    with _CL:
        c = _CACHE.get(slug)
        if c and time.time() - c[0] < ttl: return c[1]
        ev = _INFLIGHT.get(slug); owner = ev is None
        if owner: ev = _INFLIGHT[slug] = threading.Event()
    if not owner:
        ev.wait(25); c = _CACHE.get(slug)
        if c: return c[1]
        raise RuntimeError("price lookup failed")
    try:
        val = price_fn(slug)
        with _CL: _CACHE[slug] = (time.time(), val)
        return val
    finally:
        with _CL: _INFLIGHT.pop(slug, None)
        ev.set()

def one_row(found, n):
    """OCR sometimes also matches names elsewhere on screen. The reward cards sit in one row, so keep the n names that share a height."""
    best = max(found, key=lambda f: sum(abs(g["y"] - f["y"]) < 80 for g in found))
    row = [g for g in found if abs(g["y"] - best["y"]) < 80]
    return sorted(row, key=lambda g: g["x"])[:n]

def build_rows(found, price_fn, mine_slug=None, on_update=None):
    """Rows appear at once with names (and cached prices); the rest are looked up in parallel and fill in as they return, without blocking.
    Returns (rows, threads)."""
    rows = [{"name": f["item"]["i18n"]["en"]["name"], "slug": f["item"]["slug"], "x": f["x"], "mine": f["item"]["slug"] == mine_slug,
             "ducats": f["item"].get("ducats"), "plat": None, "loading": bool(f["item"]["slug"])} for f in found]
    def one(r):
        if not r["slug"]: r["note"] = "not tradable"; r["loading"] = False; return
        try: r.update(price_of(r["slug"], price_fn))
        except Exception as e: r["err"] = str(e)[:60]
        r["loading"] = False
        if on_update: on_update(rows)
    for r in rows:                                          # cached prices fill in before the first draw
        c = _CACHE.get(r["slug"]) if r["slug"] else None
        if c and time.time() - c[0] < 600: r.update(c[1]); r["loading"] = False
        elif not r["slug"]: r["note"] = "not tradable"; r["loading"] = False
    if on_update: on_update(rows)
    ths = [threading.Thread(target=one, args=(r,), daemon=True) for r in rows if r["loading"]]
    [t.start() for t in ths]
    return rows, ths

def save(entry):
    os.makedirs(os.path.dirname(HIST), exist_ok=True)
    with open(HIST, "a", encoding="utf-8") as f: f.write(json.dumps(entry) + "\n")

def history(n=50):
    try: rows = [json.loads(l) for l in open(HIST, encoding="utf-8") if l.strip()]
    except OSError: rows = []
    return rows[-n:][::-1]

def watch(items_fn, price_fn, log=None, logfile=LOGS, ocr_image=None, poll=0.1):
    """Tail EE.log forever; on each fissure reward screen, read it and fill STATE."""
    note = (lambda *a: log.info(*a)) if log else (lambda *a: None)
    threading.Thread(target=OCR.warm, daemon=True).start()          # start the reader now so the first fissure isn't slow
    pos = None; mine = {"slug": None, "name": None}; busy = threading.Lock(); kicked = {"t": 0}
    clock = {"base": float("inf")}                    # smallest (wall clock - game clock) seen = the offset when the log was flushed with no lag; anything above it is lag
    lag = {}
    conf = {"ok": False}                               # the log has confirmed rewards are being handed out (its lines can lag by many seconds: EE.log is written in 4 KB blocks)
    squad = {"ids": set(), "all": False}              # players seen in the log, so we know how many cards to expect

    def cycle(rid):
        """Read the reward screen again and again until the cards are found or the screen closes, so alt-tabbing away and back still works."""
        if not busy.acquire(blocking=False): return
        try:
            items = items_fn(); cands = candidates(items); start = time.time(); same = 0; shown_n = 0; rows = []; ths = []
            def gone(): return STATE["id"] != rid or STATE["state"] == "closed" or time.time() - start > 45
            def update(rs):
                if gone(): return
                for r in rs: r["mine"] = bool(mine["slug"]) and r["slug"] == mine["slug"]      # our own item is only known once the log catches up
                STATE.update(state="ready", items=list(rs), best=pick_best(rs), t=time.time())
            if mine["slug"]: threading.Thread(target=lambda s=mine["slug"]: price_of(s, price_fn), daemon=True).start()     # our own card's price, while the screen is still drawing
            while not gone():
                r = run_ocr(ocr_image); found = match(r["lines"], cands)
                exp = len(squad["ids"]) if squad["all"] else 0                  # cards on screen = players in the squad, once the log says everyone's rewards are in
                if found and (not exp or len(found) < exp):                     # a card may be unreadable at 1x (name over artwork): look at the name row zoomed and try the scraps
                    more = zoom_scraps(r["lines"], found, ocr_image)
                    found = sorted(found + fragments(r["lines"] + more, cands, found), key=lambda f: f["x"])
                if exp and len(found) > exp: found = one_row(found, exp)
                elif found and not conf["ok"]:                                  # not confirmed yet: only trust names laid out as one row of 2+ cards (not an inventory grid or relic picker)
                    found = found if len(found) >= 2 and len(one_row(found, len(found))) == len(found) else []
                if not r["front"] and not found and conf["ok"]:
                    STATE.update(state="reading", msg="Warframe isn't in front. Switch back to it and the rewards will be read.", t=STATE["t"])
                elif found:
                    STATE["msg"] = ""
                    if len(found) > shown_n:
                        shown_n = len(found); rows, ths = build_rows(found, price_fn, mine["slug"], update); same = 0
                    else: same += 1
                    if (exp and len(found) >= exp) or len(found) >= 4 or same >= 3 or (ocr_image and len(found) >= 2): break      # all cards found, or nothing new for a few reads
                else: STATE["msg"] = ""
                time.sleep(0.03)
            [t.join(max(0.1, 25 - (time.time() - start))) for t in ths]       # prices are already on screen as they arrive; wait here only so the saved history has them
            while not conf["ok"] and not gone(): time.sleep(0.2)             # let the lagging log lines say which card is ours
            if STATE["id"] != rid: return
            for r in rows: r["mine"] = bool(mine["slug"]) and r["slug"] == mine["slug"]
            if not rows and not conf["ok"]:                      # a screen that never turned out to hand out rewards: stay silent
                if STATE["state"] != "closed": STATE.update(state="idle", items=[], best=None, msg="", t=time.time())
                return
            if mine["slug"] and not any(r["mine"] for r in rows) and mine["name"]:        # OCR never saw our own card: still show it
                try: extra = {"name": mine["name"], "slug": mine["slug"], "x": 0, "mine": True, "ducats": None, **price_of(mine["slug"], price_fn)}
                except Exception: extra = {"name": mine["name"], "slug": mine["slug"], "x": 0, "mine": True}
                rows.insert(0, extra)
            if not rows: STATE.update(state="ready", items=[], best=None, t=time.time(), msg="Couldn't read the reward screen. Make sure Warframe is in Borderless or Windowed Fullscreen.")
            else: STATE.update(state="ready", items=list(rows), best=pick_best(rows), t=time.time(), msg="")
            best = STATE["best"]
            note("Fissure rewards read in %.1fs: %s; best: %s", time.time() - start, ", ".join(f'{r["name"]} {r.get("plat")}p' for r in rows) or "nothing", rows[best]["name"] if best is not None and rows else "n/a")
            if rows: save({"t": time.time(), "mine": mine["name"], "best": rows[best]["name"] if best is not None else None,
                           "items": [{"name": r["name"], "plat": r.get("plat"), "ducats": r.get("ducats")} for r in rows]})
        except Exception as e:
            STATE.update(state="ready", msg="Reading the screen failed: " + str(e)[:80]); note("Fissure OCR failed: %s", e)
        finally: busy.release()

    def start():
        kicked["t"] = time.time(); threading.Thread(target=cycle, args=(STATE["id"],), daemon=True).start()

    def kick():
        """A log line proved rewards are being handed out: trust whatever the screen shows, and start reading if the screen-open line was missed."""
        conf["ok"] = True
        if STATE["state"] == "idle": STATE.update(state="reading", t=time.time())
        if time.time() - kicked["t"] > 60: start()

    while True:
        try:
            if not os.path.exists(logfile): time.sleep(5); continue
            size = os.path.getsize(logfile)
            if pos is None: pos = size                         # start at the end: only new events count
            if size < pos: pos = 0; clock["base"] = float("inf")   # the game restarted and rewrote the log
            if size > pos:
                with open(logfile, "rb") as f:
                    f.seek(pos); chunk = f.read(size - pos); pos = size
                text = chunk.decode("utf-8", "replace").splitlines(); wall = time.time()
                for l in reversed(text):
                    m = re.match(r"(\d+\.\d+) ", l)
                    if m: clock["base"] = min(clock["base"], wall - float(m.group(1))); break
                for line in text:
                    m = re.match(r"(\d+\.\d+) ", line); late = (wall - float(m.group(1)) - clock["base"]) if m else 0
                    if "Created /Lotus/Interface/ProjectionRewardChoice.swf" in line and time.time() - kicked["t"] > 60:
                        # This line arrives on time (the screen's loading output flushes it), the rewards lines can lag. So start reading the screen now.
                        STATE.update(state="idle", items=[], best=None, mine=None, msg="", t=time.time(), id=STATE["id"] + 1); mine.update(slug=None, name=None); squad.update(ids=set(), all=False); conf["ok"] = False
                        lag.clear(); lag["open"] = late; start()
                        note("Fissure: screen-open line reached the log %.1fs after the game wrote it", late)
                    elif "VoidProjections: Client got reward info from " in line or "VoidProjections: Still waiting on response from " in line:
                        squad["ids"].add(line.rsplit(" ", 1)[1].strip())
                    elif "VoidProjections: Client has reward info for all players now" in line: squad["all"] = True; kick()
                    elif "local player gets reward" in line:
                        path = line.split("local player gets reward", 1)[1].strip()
                        it = mine_item(path, items_fn()) if path != "NULL" else None
                        mine.update(slug=it["slug"] if it else None, name=it["i18n"]["en"]["name"] if it else None); STATE["mine"] = mine["name"]
                        if it and it.get("slug"): threading.Thread(target=lambda s=it["slug"]: price_of(s, price_fn), daemon=True).start()
                        kick()
                    elif "ProjectionRewardChoice.lua: Got rewards" in line:
                        if "rewards" not in lag: lag["rewards"] = late; note("Fissure: 'Got rewards' line reached the log %.1fs after the game wrote it", late)
                        kick()
                    elif "Relic reward screen shut down" in line or "CloseVoidProjectionRewardScreen" in line:
                        kicked["t"] = 0; STATE.update(state="closed", t=time.time())
        except Exception as e:
            note("Fissure watcher error: %s", e); time.sleep(3)
        time.sleep(poll)
