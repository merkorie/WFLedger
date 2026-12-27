"""Local dashboard for your warframe.market + Kronos tools. Run:  python server.py
Binds to 127.0.0.1 only. Token comes from env var WFM_JWT (never stored on disk).
Every /api request needs the per-run secret embedded in the page, so other sites can't read from it or drive it.
"""
import json, os, queue, re, secrets, sys, threading, time, tomllib, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import logging, logging.handlers

# One readable log for everything the app does: logs/tenno-ledger.log (1 MB per file, 5 kept). The market token is never written to it.
LOGDIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
LOGFILE = os.path.join(LOGDIR, "tenno-ledger.log")
os.makedirs(LOGDIR, exist_ok=True)
LOG = logging.getLogger("ledger")
if not LOG.handlers:
    LOG.setLevel(logging.INFO)
    _h = logging.handlers.RotatingFileHandler(LOGFILE, maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    _h.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S"))
    LOG.addHandler(_h); LOG.propagate = False

import wfm, inventory, features, gamedata, notes, notifier, trades, sync as invsync

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("WFL_PORT", 8765))
# Windows otherwise lets a second copy listen on the same port, so an old server keeps answering after a "restart"
ThreadingHTTPServer.allow_reuse_address = os.name != "nt"
SECRET = secrets.token_urlsafe(16)
SCHEME = os.environ.get("WFM_SCHEME", "Bearer")
LOCK = threading.Lock()                       # wfm.call keeps global rate-limit state
def settings_path(): return os.path.join(HERE, "settings.json")
def get_settings():
    try: return json.load(open(settings_path()))
    except (OSError, ValueError): return {"auto_sync": False}
def set_settings(d): json.dump(d, open(settings_path(), "w"))

# Autolist filters you can edit on the "Autolist filters" tab. They're saved in settings.json and laid over rules.toml,
# so rules.toml keeps its comments and stays the fallback. (autolist.enabled is deliberately NOT editable here: it's the safety switch.)
FILTER_FIELDS = [   # (path, kind, min, max, label)
    ("autolist.keep.primes", "int", 0, 9999, "Keep back: prime parts"), ("autolist.keep.relics", "int", 0, 9999, "Keep back: relics"),
    ("autolist.keep.mods", "int", 0, 9999, "Keep back: mods"), ("autolist.keep.arcanes", "int", 0, 9999, "Keep back: arcanes"),
    ("autolist.min_price.primes", "int", 0, 100000, "Minimum price: prime parts"), ("autolist.min_price.relics", "int", 0, 100000, "Minimum price: relics"),
    ("autolist.min_price.mods", "int", 0, 100000, "Minimum price: mods"), ("autolist.min_price.arcanes", "int", 0, 100000, "Minimum price: arcanes"),
    ("autolist.skip_syndicate_mods", "bool", 0, 0, "Skip syndicate mods"), ("autolist.list_relics", "bool", 0, 0, "List relics"),
    ("autolist.pace", "int", 1, 5, "Selling pace"),
    ("autolist.order_limit", "int", 1, 10000, "Listing limit"), ("autolist.round_size", "int", 5, 500, "Changes per round"),
    ("autolist.round_pause", "int", 0, 600, "Seconds between rounds"), ("protect.unbuilt_prime_parts", "bool", 0, 0, "Protect unbuilt primes"),
]
def _dig(d, path):
    for k in path.split("."):
        if not isinstance(d, dict) or k not in d: return None
        d = d[k]
    return d
def _put(d, path, v):
    *ks, last = path.split(".")
    for k in ks: d = d.setdefault(k, {})
    d[last] = v

def rules_file(): return tomllib.load(open(os.path.join(HERE, "rules.toml"), "rb"))
def rules():
    r = rules_file(); ov = get_settings().get("filters", {})
    for path, kind, *_ in FILTER_FIELDS:
        if path in ov: _put(r, path, ov[path])
    return r

def clean_filters(raw):
    """Validate what the page sent: {path: value} for known fields only."""
    out = {}
    for path, kind, lo, hi, label in FILTER_FIELDS:
        if path not in raw: continue
        v = raw[path]
        if kind == "bool": out[path] = bool(v)
        else:
            try: n = int(float(v))
            except (TypeError, ValueError): raise ValueError(f"{label}: '{v}' isn't a number")
            if not lo <= n <= hi: raise ValueError(f"{label} must be between {lo} and {hi}")
            out[path] = n
    return out

def nfs_key(slug, rank, subtype): return f'{slug}|{"null" if rank is None else rank}|{"null" if subtype is None else subtype}'

ACTLOG = os.path.join(HERE, "actions.jsonl")
def log_action(kind, item, detail="", ok=True, source="manual"):
    """One line per change made on warframe.market (kept in actions.jsonl next to the app)."""
    try:
        with open(ACTLOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": time.time(), "kind": kind, "item": item, "detail": detail, "ok": ok, "source": source}) + "\n")
    except OSError: pass
    (LOG.info if ok else LOG.warning)("%s [%s]: %s%s", kind, source, item, f" - {detail}" if detail else "")

def read_log(n=150):
    try: lines = open(ACTLOG, encoding="utf-8").read().splitlines()[-n:]
    except OSError: return []
    out = []
    for l in reversed(lines):
        try: out.append(json.loads(l))
        except ValueError: pass
    return out

def api(method, path, body=None, **kw):
    if kw.get("auth") and not os.environ.get("WFM_JWT"):
        raise RuntimeError("no market token: set WFM_JWT in the terminal that starts server.py")
    with LOCK: return wfm.call(method, path, body, scheme=SCHEME, **kw)


# ---------- market token: kept in memory; optionally saved encrypted for this Windows user (DPAPI) ----------
import ctypes, ctypes.wintypes as _W
TOKEN_FILE = os.path.join(HERE, "token.dat")
USER = {"name": None}

class _BLOB(ctypes.Structure):
    _fields_ = [("cbData", _W.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

def _blob(b): return _BLOB(len(b), ctypes.cast(ctypes.create_string_buffer(b, len(b)), ctypes.POINTER(ctypes.c_char)))

def dpapi(data, protect):
    out = _BLOB(); f = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    if not f(ctypes.byref(_blob(data)), None, None, None, None, 0, ctypes.byref(out)): raise OSError("DPAPI failed")
    try: return ctypes.string_at(out.pbData, out.cbData)
    finally: ctypes.windll.kernel32.LocalFree(out.pbData)

_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")
_KEY_RE = re.compile(r"""^\s*["']?(authorization|jwt|bearer|token|access_?token|cookie)["']?\s*[:=]\s*""", re.I)

def clean_token(t):
    """Accept whatever got pasted (JWT:"abc", Authorization: Bearer abc, JWT=abc; Path=/, quotes, newlines)
    and return just the token."""
    t = (t or "").strip()
    m = _JWT_RE.search(t)                 # a normal JWT: take exactly that, ignore the wrapping text
    if m: return m.group(0)
    for _ in range(3):                    # otherwise peel off wrappers: key:/key=, Bearer/JWT, quotes, ; and spaces
        before = t
        t = _KEY_RE.sub("", t)
        t = re.sub(r"^(bearer|jwt)\s+", "", t, flags=re.I)
        t = t.strip().strip(";,").strip().strip("\"'").strip()
        if t == before: break
    return re.split(r"[;\s]", t, maxsplit=1)[0]

def connect(token, remember):
    """Try the token with each header style; keep the one warframe.market accepts."""
    global SCHEME
    token = clean_token(token)
    if len(token) < 20 or " " in token: raise ValueError("that doesn't look like a token")
    os.environ["WFM_JWT"] = token
    errs = []
    for sch in ("Bearer", "JWT"):
        SCHEME = sch
        try:
            me = api("GET", "/me", auth=True)["data"]
            USER["name"] = me.get("ingameName") or me.get("slug") or "connected"
            if remember: open(TOKEN_FILE, "wb").write(dpapi(token.encode(), True))
            LOG.info("Logged in to warframe.market as %s (saved on this PC: %s)", USER["name"], bool(remember))
            return USER["name"]
        except Exception as e:
            m = re.search(r"-> (\d{3}) '(.*)'", str(e), re.S)
            codes = re.findall(r'"(app\.[A-Za-z.]+)"', m.group(2)) if m else []
            errs.append(f"{sch}: {m.group(1) if m else 'no response'} {' '.join(codes) or (str(e)[:120] if not m else '')}")
    os.environ.pop("WFM_JWT", None); USER["name"] = None; SCHEME = "Bearer"
    LOG.warning("Login refused by warframe.market: %s", " | ".join(errs))
    raise ValueError("warframe.market refused the token. What it said: " + " | ".join(errs) +
                     f". (Token received: {len(token)} characters, starts \"{token[:3]}\", {token.count('.')} dots. A real one is a few hundred characters starting \"eyJ\" with 2 dots.)")

def disconnect():
    LOG.info("Logged out; saved token removed")
    os.environ.pop("WFM_JWT", None); USER["name"] = None
    if os.path.exists(TOKEN_FILE): os.remove(TOKEN_FILE)

def load_saved_token():
    if os.path.exists(TOKEN_FILE) and not os.environ.get("WFM_JWT"):
        try: connect(dpapi(open(TOKEN_FILE, "rb").read(), False).decode(), True)
        except Exception: pass                      # expired or unreadable: user pastes a new one

# ---------- price cache, filled by one background worker ----------
PRICES, PQ = {}, queue.Queue()
PP = os.path.join(HERE, ".prices.json")
try:
    PRICES = {tuple(json.loads(k)): v for k, v in json.load(open(PP)).items()}
except (OSError, ValueError): pass
PROG = {"done": 0, "total": 0}

def key(slug, rank, subtype): return (slug, rank, subtype)

# ---------- demand: how often each item really trades ----------
DP = os.path.join(HERE, ".demand.json")
try: DEMAND = json.load(open(DP))
except (OSError, ValueError): DEMAND = {}

def demand_fetch(slug, max_age=6 * 3600):
    d = DEMAND.get(slug)
    if d and time.time() - d["ts"] < max_age and all("price" in r for r in d["rows"]): return
    try:
        with LOCK: rows = wfm.stats_volume(slug)
        DEMAND[slug] = {"ts": time.time(), "rows": rows}
    except Exception as e:
        DEMAND[slug] = {"ts": time.time() - max_age + 600, "rows": DEMAND.get(slug, {}).get("rows", [])}      # retry in 10 minutes
        LOG.warning("Demand lookup failed for %s: %s", slug, str(e)[:100])

def demand_save():
    try: json.dump(DEMAND, open(DP, "w"))
    except OSError: pass

def per_day(slug, rank, subtype):
    """Market-wide trades per day for this exact rank / refinement (None if unknown)."""
    d = DEMAND.get(slug)
    if not d: return None
    for r in d["rows"]:
        if (r["rank"] or 0) == (rank or 0) and r["subtype"] == subtype: return r["per_day"]
    return 0.0

def avg_sold(slug, rank, subtype):
    """Average price this exact rank / refinement sold for over the last 14 days (None if unknown)."""
    d = DEMAND.get(slug)
    for r in (d or {}).get("rows", []):
        if (r["rank"] or 0) == (rank or 0) and r["subtype"] == subtype: return r.get("price")
    return None

def slot_value(price, qty, pd):
    """What a listing is worth in a week: price x the units likely to sell (market volume caps it). Unknown demand counts as a modest 3 units."""
    units = min(qty, pd * 7) if pd is not None else min(qty, 3)
    return round(price * units, 1)

def price_worker():
    while True:
        k = PQ.get()
        try:
            t = api("GET", f"/orders/item/{k[0]}/top" + _q(k[1], k[2]))["data"]
            PRICES[k] = {"sell": t["sell"][0]["platinum"] if t["sell"] else None,
                         "buy": max((o["platinum"] for o in t["buy"]), default=None),
                         "sells": [o["platinum"] for o in t["sell"]], "n_sell": len(t["sell"]), "ts": time.time()}
        except Exception as e:
            PRICES[k] = {"err": str(e)[:80], "ts": time.time()}; LOG.warning("Price lookup failed for %s: %s", k[0], str(e)[:100])
        demand_fetch(k[0])
        PROG["done"] += 1
        if PQ.empty():
            demand_save()
            json.dump({json.dumps(list(k)): v for k, v in PRICES.items()}, open(PP, "w"))

def _q(rank, subtype):
    q = [f"{n}={v}" for n, v in (("rank", rank), ("subtype", subtype)) if v is not None]
    return "?" + "&".join(q) if q else ""

def queue_prices(ks):
    fresh = time.time() - 900
    todo = [k for k in ks if PRICES.get(k, {}).get("ts", 0) < fresh]
    PROG["done"], PROG["total"] = 0, len(todo)
    for k in todo: PQ.put(k)

# ---------- derived views ----------
def holdings():
    items = wfm.items_cached()
    name = {i["slug"]: i["i18n"]["en"]["name"] for i in items}
    r = rules(); al = r.get("autolist", {}); keep, floor = al.get("keep", {}), al.get("min_price", {})
    d = r["defaults"]; out = []; st = get_settings(); favs = set(st.get("favorites", [])); nfs = set(st.get("not_for_sale", []))
    for h in inventory.holdings(items):
        k = key(h["slug"], h["rank"], h["subtype"]); p = PRICES.get(k, {})
        k_nfs = nfs_key(h["slug"], h["rank"], h["subtype"]) in nfs
        qty = 0 if k_nfs else max(h["count"] - keep.get(h["cat"], 0), 0)       # "not for sale" = nothing is ever spare
        sugg = None
        if p.get("sell") is not None:
            sugg = max(p["sell"] - d["undercut"], d["min_price"])
            if p.get("sells"): sugg = wfm.pace_price(p["sells"], d, r.get("autolist", {}).get("pace", 1), avg_sold(h["slug"], h["rank"], h["subtype"]))
        out.append({**h, "name": name.get(h["slug"], h["slug"]), "tradable": h["slug"] in name,
                    "protected": h["built"] is False, "nfs": k_nfs, "fav": f'{h["slug"]}|{"null" if h["rank"] is None else h["rank"]}|{"null" if h["subtype"] is None else h["subtype"]}' in favs, "sell_qty": qty, "sell": p.get("sell"),
                    "buy": p.get("buy"), "suggest": sugg, "per_day": per_day(h["slug"], h["rank"], h["subtype"]),
                    "below_floor": sugg is not None and sugg < floor.get(h["cat"], 0),
                    "value": (p["sell"] or 0) * h["count"] if p.get("sell") is not None else None})
    return out

def ducats_view():
    """Ducanator rows: each ducat-able part with its spare count (after protect, keep-counts and Not for sale) and cached market price."""
    r = rules(); keep = r.get("autolist", {}).get("keep", {}).get("primes", 0); protect = r.get("protect", {}).get("unbuilt_prime_parts", True)
    nfs = set(get_settings().get("not_for_sale", [])); rows = []
    for h in inventory.ducat_parts(wfm.items_cached()):
        k = key(h["slug"], None, None); p = PRICES.get(k, {}) if h["slug"] else {}
        kept = "not built yet" if protect and h["built"] is False else "not for sale" if h["slug"] and nfs_key(*k) in nfs else ""
        rows.append({**h, "kept": kept, "spare": 0 if kept else max(h["count"] - keep, 0), "sell": p.get("sell"),
                     "priced_at": p.get("ts") if "sell" in p else None, "per_day": per_day(*k) if h["slug"] else None})
    balance = inventory._j(inventory.INV).get("PrimeTokens")
    return {"rows": rows, "keep": keep, "balance": balance, "progress": PROG}

def my_orders_view():
    ids = {i["id"]: i for i in wfm.items_cached()}
    res = []
    for o in api("GET", "/orders/my", auth=True)["data"]:
        it = ids.get(o["itemId"], {}); slug = it.get("slug", o["itemId"])
        p = PRICES.get(key(slug, o.get("rank"), o.get("subtype")), {})
        res.append({"id": o["id"], "type": o["type"], "slug": slug, "platinum": o["platinum"],
                    "name": it.get("i18n", {}).get("en", {}).get("name", slug),
                    "quantity": o["quantity"], "rank": o.get("rank"), "subtype": o.get("subtype"),
                    "market_sell": p.get("sell"), "visible": o.get("visible", True)})
    return res

def hidden_plan(only=None):
    """For each hidden SELL order: what price it would get now and whether it's safe to show it again."""
    r = rules(); prot = set()
    try: prot, _ = wfm.protected_slugs(r)
    except Exception as e: LOG.warning("Couldn't check protected prime parts: %s", e)
    held = {}
    for h in inventory.holdings(wfm.items_cached()): held[(h["slug"], h["rank"], h["subtype"])] = h["count"]
    plan = []
    for o in my_orders_view():
        if o["type"] != "sell" or o["visible"] or (only is not None and o["id"] not in only): continue
        new, d, note = api_target(o, r)
        have = held.get((o["slug"], o["rank"], o["subtype"]), 0)
        row = {"id": o["id"], "name": o["name"], "rank": o["rank"], "subtype": o["subtype"], "quantity": o["quantity"], "have": have,
               "current": o["platinum"], "new": new, "problem": ""}
        if o["slug"] in prot: row["problem"] = "its prime isn't built (protected)"
        elif have < o["quantity"]: row["problem"] = f"you hold {have}, listed {o['quantity']}"
        elif new is None: row["problem"] = note or "no price found"
        elif abs(new - o["platinum"]) > d["max_change"]: row["problem"] = f"change of {new - o['platinum']:+d}p is over your max_change ({d['max_change']}p)"
        plan.append(row)
    return plan

def api_target(o, r):
    with LOCK: return wfm.target(o["slug"], {"id": o["id"]}, r, o["rank"], o["subtype"], avg_sold(o["slug"], o["rank"], o["subtype"]))

_TRACKED = {"prime", "relic", "mod", "arcane_enhancement"}
def tracked_slugs():
    """Items whose stock we can actually see in your inventory (prime parts, relics, mods, arcanes; not full sets or anything else).
    A listing for anything else is never auto-removed, because 'not in inventory' wouldn't mean 'sold'."""
    return {i["slug"] for i in wfm.items_cached() if _TRACKED & set(i.get("tags", [])) and "set" not in i.get("tags", [])}

def sync_plan(orders=None):
    """Compare your sell orders to what you actually hold (a trade went through => you hold less)."""
    orders = orders if orders is not None else my_orders_view()
    held = {}
    for h in inventory.holdings(wfm.items_cached()):
        held[(h["slug"], h["rank"], h["subtype"])] = h["count"]
    plan = []
    tr = tracked_slugs()
    for o in orders:
        if o["type"] != "sell" or o["slug"] not in tr: continue
        have = held.get((o["slug"], o["rank"], o["subtype"]), 0)
        if have < o["quantity"]:
            plan.append({"id": o["id"], "name": o["name"], "listed": o["quantity"], "have": have,
                         "action": "delete" if have <= 0 else "set_quantity"})
    return plan

def apply_sync(plan, source="auto"):
    """Remove or shrink listings for items you no longer hold (i.e. they sold). One failure doesn't stop the rest."""
    done = 0
    for p in plan:
        why = f'sold: you hold {p["have"]}, had {p["listed"]} listed'
        try:
            if p["action"] == "delete": api("DELETE", f"/order/{p['id']}", auth=True); log_action("removed listing", p["name"], why, True, source)
            else: api("PATCH", f"/order/{p['id']}", {"quantity": p["have"]}, auth=True); log_action("lowered quantity", p["name"], f'{p["listed"]} -> {p["have"]} ({why})', True, source)
            done += 1
        except Exception as e: log_action("remove failed" if p["action"] == "delete" else "quantity failed", p["name"], str(e)[:140], False, source)
    return done

def auto_sync_loop():
    """Every 30 s: if your inventory changed since the last check (a trade sold something) and you're logged in,
    remove/shrink the listings for what you no longer hold. Also checks once right after you log in."""
    checked = None
    while True:
        try:
            m = os.path.getmtime(inventory.INV)
            if m != getattr(auto_sync_loop, "rec", 0):
                features.record(wfm.items_cached()); auto_sync_loop.rec = m
            if get_settings().get("auto_sync") and os.environ.get("WFM_JWT") and m != checked and AUTO["state"] != "applying":
                n = apply_sync(sync_plan()); checked = m
                if n: AUTO["msg"] = f"{n} sold listing(s) removed automatically (see Activity below)."
        except Exception as e: log_action("check failed", "auto removal of sold listings", str(e)[:140], False, "auto")
        time.sleep(30)

GD = {"running": False, "msg": None}
def run_gamedata():
    if GD["running"]: return
    GD["running"] = True
    try:
        r = gamedata.update(); GD["msg"] = f"game data updated ({r['updated']} files)" if r["ok"] else "some files failed: " + "; ".join(r["failed"])[:150]
    except Exception as e: GD["msg"] = "update failed: " + str(e)[:100]
    finally: GD["running"] = False

SYNC = {"running": False, "msg": None, "ok": None, "time": None}
def run_inventory_sync(full=True):
    if SYNC["running"]: return
    SYNC["running"] = True
    try:
        r = invsync.sync(full)
        if r.get("waiting"): return                     # automatic check, no session to pick up yet: say nothing, change nothing
        changed = (SYNC["ok"], SYNC["msg"]) != (r["ok"], r["message"])
        SYNC.update(ok=r["ok"], msg=r["message"], time=time.time() if r["ok"] else SYNC["time"])
        if changed: (LOG.info if r["ok"] else LOG.warning)("Inventory sync: %s", r["message"])      # one line per change, not one per 5-minute check
        if r["ok"]:
            inventory.INV = invsync.OUT
            features.record(wfm.items_cached())
            if get_settings().get("auto_sync") and os.environ.get("WFM_JWT"): apply_sync(sync_plan())
    except Exception as e:
        SYNC.update(ok=False, msg="sync failed: " + str(e)[:120]); LOG.exception("Inventory sync crashed")
    finally:
        SYNC["running"] = False

def auto_inv_loop():
    """With a session already picked up: refresh every 5 min (a plain request, no memory scan).
    Without one: scan memory only right after the game's own inventory call shows in EE.log (the session string is freshest then), or every 15 min as a fallback."""
    import fissure
    pos = None; next_t = time.time() + 300; last_full = time.time()
    while True:
        time.sleep(2)
        try:
            hit = False
            if os.path.exists(fissure.LOGS):
                size = os.path.getsize(fissure.LOGS)
                if pos is None or size < pos: pos = size
                if size > pos:
                    with open(fissure.LOGS, "rb") as f: f.seek(pos); hit = b"inventory.php" in f.read(size - pos)
                    pos = size
            if not (get_settings().get("auto_inv") and invsync.warframe_pid()): continue
            now = time.time(); have = bool(invsync._tok["auth"])
            if have: due = now >= next_t
            else: due = (hit and now - last_full > 20) or now - last_full > 900
            if due:
                run_inventory_sync(full=not have); next_t = now + 300
                if not have: last_full = now
        except Exception: LOG.exception("Automatic inventory sync failed")

WS = {"t": 0, "d": None}
def worldstate():
    """Community world-state feed (api.warframestat.us), cached 60s."""
    if WS["d"] and time.time() - WS["t"] < 60: return WS["d"]
    import subprocess
    p = subprocess.run(["curl.exe", "-sSL", "--max-time", "30", "https://api.warframestat.us/pc?language=en"],
                       capture_output=True, text=True, encoding="utf-8")
    if p.returncode: raise RuntimeError("couldn't reach the world-state feed")
    d = json.loads(p.stdout)
    cyc = lambda k: {kk: d[k].get(kk) for kk in ("activation", "expiry", "state")} if d.get(k) else None
    bt = d.get("voidTrader") or {}
    arb = d.get("arbitration") or {}
    out = {
        "cycles": {n: cyc(k) for n, k in (("Earth", "earthCycle"), ("Cetus", "cetusCycle"), ("Orb Vallis", "vallisCycle"),
                                          ("Cambion Drift", "cambionCycle"), ("Duviri", "duviriCycle"), ("Zariman", "zarimanCycle")) if d.get(k)},
        "fissures": [{k: f.get(k) for k in ("node", "missionType", "enemy", "tier", "tierNum", "isHard", "isStorm", "expiry")}
                     for f in d.get("fissures", []) if not f.get("expired")],
        "sortie": {"boss": (d.get("sortie") or {}).get("boss"), "expiry": (d.get("sortie") or {}).get("expiry"),
                   "variants": [{k: v.get(k) for k in ("missionType", "modifier", "node")} for v in (d.get("sortie") or {}).get("variants", [])]},
        "archon": {"boss": (d.get("archonHunt") or {}).get("boss"), "expiry": (d.get("archonHunt") or {}).get("expiry"),
                   "missions": [{k: m.get(k) for k in ("type", "node")} for m in (d.get("archonHunt") or {}).get("missions", [])]},
        "baro": {"character": bt.get("character"), "location": bt.get("location"), "activation": bt.get("activation"),
                 "expiry": bt.get("expiry"), "inventory": [{"item": i.get("item"), "ducats": i.get("ducats"), "credits": i.get("credits")}
                                                          for i in bt.get("inventory", [])]},
        "steelpath": {"reward": (d.get("steelPath") or {}).get("currentReward"), "expiry": (d.get("steelPath") or {}).get("expiry")},
        "nightwave": [{"title": c.get("title"), "desc": c.get("desc"), "rep": c.get("reputation"), "daily": c.get("isDaily"), "expiry": c.get("expiry")}
                      for c in (d.get("nightwave") or {}).get("activeChallenges", [])],
        "arbitration": ({k: arb.get(k) for k in ("node", "enemy", "type", "expiry")}
                        if arb.get("activation", "").startswith("20") else None),
        "ts": d.get("timestamp"),
    }
    WS["d"], WS["t"] = out, time.time(); return out

NOTIF = {"history": [], "seen": set(), "primed": False}
def notify_loop():
    """Every minute: check world state / foundry against your rules and show a Windows toast for anything new.
    The first pass after startup only records what's already active, so you don't get a burst of old alerts."""
    while True:
        try:
            r = notifier.merged(get_settings().get("notify"))
            if r["enabled"]:
                ev = notifier.evaluate(r, worldstate(), features.foundry(), NOTIF["seen"])
                for k, title, msg in ev:
                    NOTIF["seen"].add(k)
                    if NOTIF["primed"]:
                        notifier.toast(title, msg)
                        NOTIF["history"].insert(0, {"t": time.time(), "title": title, "msg": msg}); del NOTIF["history"][50:]
                NOTIF["primed"] = True
            else:
                NOTIF["primed"] = False             # re-prime next time it's switched on
        except Exception: LOG.exception("Notification check failed")
        time.sleep(60)

SCAN = {"state": "idle", "data": None, "ts": 0}
def run_scan():
    SCAN["state"] = "running"
    try:
        items = wfm.items_cached(); by_id = {i["id"]: i for i in items}
        nm = lambda i: i["i18n"]["en"]["name"]
        recent = api("GET", "/orders/recent")["data"]
        act = {}
        for o in recent: act[o["itemId"]] = act.get(o["itemId"], 0) + 1
        sets = [i for i in items if "set" in i.get("tags", []) and "prime" in i.get("tags", [])]
        heat = lambda s: sum(c for k, c in act.items()
                             if by_id.get(k, {}).get("slug", "").startswith(s["slug"][:-4]))
        sets.sort(key=heat, reverse=True)
        arb = []
        for s in sets[:40]:
            parts = api("GET", f"/item/{s['slug']}/set")["data"]["items"]
            cost, ok = 0, True
            for p in parts:
                if p["slug"] == s["slug"]: continue
                t = api("GET", f"/orders/item/{p['slug']}/top")["data"]["sell"]
                if not t: ok = False; break
                cost += t[0]["platinum"] * (p.get("quantityInSet") or 1)
            st = api("GET", f"/orders/item/{s['slug']}/top")["data"]
            if ok and st["sell"]:
                sell = st["sell"][0]["platinum"]
                arb.append({"name": nm(s), "parts": cost, "set": sell, "profit": sell - cost,
                            "bid": max((o["platinum"] for o in st["buy"]), default=0)})
        by = {}
        for o in recent:
            d = by.setdefault((o["itemId"], o.get("rank")), {"buy": [], "sell": []}); d[o["type"]].append(o["platinum"])
        spreads = [{"name": nm(by_id[i]), "rank": rk, "buy": max(d["buy"]), "sell": min(d["sell"]),
                    "spread": min(d["sell"]) - max(d["buy"])}
                   for (i, rk), d in by.items() if d["buy"] and d["sell"] and i in by_id]
        SCAN["data"] = {"arbitrage": sorted(arb, key=lambda r: -r["profit"])[:15],
                        "spreads": sorted(spreads, key=lambda r: -r["spread"])[:15]}
        SCAN["state"], SCAN["ts"] = "done", time.time()
    except Exception as e:
        SCAN["state"], SCAN["data"] = "error", {"error": str(e)[:200]}; LOG.exception("Market scan failed")

_SYND = {"d": None}
def syndicate_mods():
    """Slugs of tradable mods that syndicates sell for standing (Ore Gaze etc.): free to get, so never worth flagging as underpriced.
    Built from the game's drop data; switch off with skip_syndicate_mods = false under [autolist] in rules.toml."""
    if not rules().get("autolist", {}).get("skip_syndicate_mods", True): return set()
    if _SYND["d"] is None:
        names = set()
        def walk(x):
            if isinstance(x, dict):
                if "standing" in x and "item" in x: names.add(re.sub(r"\s*\([^)]*\)\s*$", "", x["item"]).lower())
                for v in x.values(): walk(v)
            elif isinstance(x, list):
                for v in x: walk(v)
        try: walk(json.load(open(os.path.join(HERE, "data", "export", "DropsAll.json"), encoding="utf-8", errors="replace")))
        except (OSError, ValueError): LOG.warning("Drop data not found, so syndicate mods aren't excluded")
        _SYND["d"] = {i["id"] for i in wfm.items_cached() if "mod" in i.get("tags", []) and i["i18n"]["en"]["name"].lower() in names}
    return _SYND["d"]

SNIPE = {"state": "idle", "done": 0, "total": 0, "rows": [], "ts": 0, "msg": ""}
def run_snipe():
    """Look at the newest sell listings, and for each item compare the cheapest one with the next-cheapest online sellers.
    Stores every listing priced below the rest; the page filters them by how far below you want."""
    if SNIPE["state"] == "running": return
    SNIPE.update(state="running", done=0, total=0, rows=[], msg="")
    try:
        items = {i["id"]: i for i in wfm.items_cached()}; me = (USER.get("name") or "").lower(); synd = syndicate_mods()
        recent = [o for o in api("GET", "/orders/recent")["data"]
                  if o["type"] == "sell" and o.get("visible", True) and o["user"].get("status") in ("ingame", "online")
                  and o["user"]["ingameName"].lower() != me and o["itemId"] in items and o["platinum"] >= 3
                  and "set" not in items[o["itemId"]].get("tags", []) and o["itemId"] not in synd]
        cand = {}
        for o in recent:
            k = (o["itemId"], o.get("rank"), o.get("subtype"))
            if k not in cand or o["platinum"] < cand[k]["platinum"]: cand[k] = o
        todo = sorted(cand.items(), key=lambda kv: -kv[1]["platinum"])[:150]
        SNIPE["total"] = len(todo); rows = []
        for (iid, rank, sub), o in todo:
            it = items[iid]
            try: top = api("GET", f"/orders/item/{it['slug']}/top" + _q(rank, sub))["data"]["sell"]
            except Exception: SNIPE["done"] += 1; continue
            others = sorted(t["platinum"] for t in top if t["id"] != o["id"] and t["user"]["ingameName"] != o["user"]["ingameName"])
            SNIPE["done"] += 1
            if len(others) < 2: continue
            ref = others[len(others) // 2]
            if ref <= o["platinum"]: continue
            nm = it["i18n"]["en"]["name"] + (f" (rank {rank})" if rank else "") + (f" ({sub})" if sub else "")
            rows.append({"name": nm, "rank": rank, "subtype": sub, "price": o["platinum"], "market": ref, "gap": ref - o["platinum"],
                         "discount": round(100 * (1 - o["platinum"] / ref)), "qty": o.get("quantity", 1),
                         "user": o["user"]["ingameName"], "status": o["user"]["status"], "created": o.get("createdAt"),
                         "whisper": f'/w {o["user"]["ingameName"]} Hi! I want to buy: "{it["i18n"]["en"]["name"]}" for {o["platinum"]} platinum. (warframe.market)'})
        LOG.info("Underpriced search: checked %d item(s), %d below the rest", len(todo), len(rows))
        SNIPE.update(state="done", rows=sorted(rows, key=lambda r: -r["gap"]), ts=time.time(), msg=f"Checked {len(todo)} items from the newest listings.")
    except Exception as e: SNIPE.update(state="error", msg=str(e)[:200]); LOG.exception("Underpriced search failed")

# ---------- flips: buy low from sellers' side of the book, sell high, sized by how often the item trades ----------
FLIP = {"state": "idle", "done": 0, "total": 0, "rows": [], "ts": 0, "msg": ""}
FLIP_CAP = 3            # one player can't trade an item more than a few times a day in practice, however busy the market is
FLIP_SHARE = 0.15       # assume you win about 15% of the market's trades in an item, because other traders compete for the same buyers and sellers

def run_flips(max_items=80):
    if FLIP["state"] == "running": return
    FLIP.update(state="running", done=0, total=0, rows=[], msg="")
    try:
        items = {i["id"]: i for i in wfm.items_cached()}; me = (USER.get("name") or "").lower(); synd = syndicate_mods()
        cand = {}
        for o in api("GET", "/orders/recent")["data"]:
            it = items.get(o["itemId"])
            if not it or "set" in it.get("tags", []) or o["itemId"] in synd or o["user"]["ingameName"].lower() == me: continue
            k = (o["itemId"], o.get("rank"), o.get("subtype")); cand[k] = cand.get(k, 0) + 1
        todo = [k for k, _ in sorted(cand.items(), key=lambda kv: -kv[1])][:max_items]
        FLIP["total"] = len(todo); rows = []
        for iid, rank, sub in todo:
            it = items[iid]; slug = it["slug"]
            try:
                t = api("GET", f"/orders/item/{slug}/top" + _q(rank, sub))["data"]; demand_fetch(slug)
            except Exception: FLIP["done"] += 1; continue
            FLIP["done"] += 1
            on = lambda o: o["user"].get("status") in ("ingame", "online") and o["user"]["ingameName"].lower() != me
            sells = sorted(o["platinum"] for o in t["sell"] if on(o)); buys = sorted((o["platinum"] for o in t["buy"] if on(o)), reverse=True)
            if not sells or not buys: continue
            ask, bid = sells[0], buys[0]; buy_at = bid + 1; sell_at = ask - 1
            pd = per_day(slug, rank, sub); ref = next((r.get("price") for r in DEMAND.get(slug, {}).get("rows", []) if (r["rank"] or 0) == (rank or 0) and r["subtype"] == sub), None)
            flag = ""
            if ref and sell_at > ref * 1.15: sell_at = int(ref * 1.1); flag = "asking prices are above recent trades, so the sell price is capped at what it really trades for"
            margin = sell_at - buy_at
            if margin < 1 or buy_at < 2: continue
            flips_day = min((pd or 0) * FLIP_SHARE, FLIP_CAP)
            nm = it["i18n"]["en"]["name"] + (f" (rank {rank})" if rank else "") + (f" ({sub})" if sub else "")
            rows.append({"name": nm, "slug": slug, "rank": rank, "subtype": sub, "bid": bid, "ask": ask, "buy_at": buy_at, "sell_at": sell_at, "margin": margin,
                         "pct": round(100 * margin / buy_at), "per_day": pd, "ref": ref, "flips_day": round(flips_day, 2), "profit_day": round(margin * flips_day, 1),
                         "roi_day": round(100 * margin * flips_day / buy_at, 1), "n_buy": len(buys), "n_sell": len(sells), "flag": flag, "relic": "relic" in it.get("tags", []), "cap": min((pd or 0) * FLIP_SHARE, FLIP_CAP)})
        demand_save()
        LOG.info("Flip scan: checked %d item(s), %d with a usable spread", len(todo), len(rows))
        FLIP.update(state="done", rows=sorted(rows, key=lambda r: -r["profit_day"]), ts=time.time(), msg=f"Checked {len(todo)} of the most active items.")
    except Exception as e: FLIP.update(state="error", msg=str(e)[:200]); LOG.exception("Flip scan failed")

# ---------- faction mods: Warframe augments that syndicates sell for standing (Ore Gaze, Pilfering Strangledome...) ----------
FACTION = {"state": "idle", "done": 0, "total": 0, "rows": [], "ts": 0, "msg": ""}

def syndicate_offers():
    """{lowercase mod name: {"standing": cheapest cost, "syndicates": [names]}} for every syndicate offering, from the game's drop data."""
    out = {}
    def walk(x, syn):
        if isinstance(x, dict):
            if "standing" in x and "item" in x:
                o = out.setdefault(re.sub(r"\s*\([^)]*\)\s*$", "", x["item"]).lower(), {"standing": x["standing"], "syndicates": []})
                o["standing"] = min(o["standing"], x["standing"])
                if syn not in o["syndicates"]: o["syndicates"].append(syn)
            for k, v in x.items(): walk(v, k if syn is None else syn)
        elif isinstance(x, list):
            for v in x: walk(v, syn)
    try: walk(json.load(open(os.path.join(HERE, "data", "export", "DropsAll.json"), encoding="utf-8", errors="replace")).get("syndicates", {}), None)
    except (OSError, ValueError): LOG.warning("Drop data not found, so syndicate mods can't be listed")
    return out

def run_factions():
    """Every tradable Warframe augment a syndicate sells for standing. These cost standing, not plat, so the useful question is which sell
    best on the market: demand (trades a day) x price. Unranked is what the syndicate hands you, so that's the rank checked."""
    if FACTION["state"] == "running": return
    FACTION.update(state="running", done=0, total=0, rows=[], msg="")
    try:
        offers = syndicate_offers()
        if not offers: raise RuntimeError("Game drop data (data/export/DropsAll.json) is missing. Refresh game data first.")
        mods = [(i, offers[i["i18n"]["en"]["name"].lower()]) for i in wfm.items_cached()
                if "mod" in i.get("tags", []) and "augment" in i.get("tags", []) and "warframe" in i.get("tags", []) and i["i18n"]["en"]["name"].lower() in offers]
        FACTION["total"] = len(mods); rows = []
        for m, off in mods:
            slug, name = m["slug"], m["i18n"]["en"]["name"]
            frame = next((t for t in m["tags"] if t not in ("mod", "warframe", "augment", "rare", "uncommon", "common", "legendary")), "")
            demand_fetch(slug)
            pd = per_day(slug, 0, None)
            avg = next((r.get("price") for r in DEMAND.get(slug, {}).get("rows", []) if (r["rank"] or 0) == 0 and r["subtype"] is None), None)
            ask = bid = None; n_sell = n_buy = 0
            if pd:                                                     # skip order lookups for mods nobody trades
                try:
                    t = api("GET", f"/orders/item/{slug}/top?rank=0")["data"]
                    sells = sorted(o["platinum"] for o in t["sell"] if o["user"].get("status") in ("ingame", "online"))
                    buys = sorted((o["platinum"] for o in t["buy"] if o["user"].get("status") in ("ingame", "online")), reverse=True)
                    ask, bid, n_sell, n_buy = (sells[0] if sells else None), (buys[0] if buys else None), len(sells), len(buys)
                except Exception as e: LOG.warning("Faction mod lookup failed for %s: %s", slug, str(e)[:100])
            FACTION["done"] += 1
            price = avg or ask or 0                                    # what it really trades for beats what sellers hope for
            rows.append({"name": name, "slug": slug, "frame": frame, "standing": off["standing"], "syndicates": off["syndicates"],
                         "ask": ask, "bid": bid, "avg": avg, "n_sell": n_sell, "n_buy": n_buy, "per_day": pd,
                         "turnover": round((pd or 0) * price, 1),       # plat changing hands per day: demand x price
                         "per_k": round(1000 * price / off["standing"], 2) if off["standing"] else 0})   # plat earned per 1,000 standing spent
        demand_save()
        LOG.info("Faction mod scan: %d syndicate augments", len(rows))
        FACTION.update(state="done", rows=sorted(rows, key=lambda r: -r["turnover"]), ts=time.time(), msg=f"Checked {len(mods)} syndicate Warframe augments (unranked).")
    except Exception as e: FACTION.update(state="error", msg=str(e)[:200]); LOG.exception("Faction mod scan failed")

def buyers_for(slug, rank, subtype):
    name = next((i["i18n"]["en"]["name"] for i in wfm.items_cached() if i["slug"] == slug), slug)
    t = api("GET", f"/orders/item/{slug}/top" + _q(rank, subtype))["data"]["buy"]
    return [{"user": o["user"]["ingameName"], "status": o["user"]["status"], "platinum": o["platinum"],
             "whisper": f'/w {o["user"]["ingameName"]} Hi! I want to sell: "{name}" for {o["platinum"]} platinum. (warframe.market)',
             "invite": f'/inv {o["user"]["ingameName"]}'} for o in t]

def sellers_for(slug):
    """Cheapest online sell orders (WTS) for one item."""
    name = next((i["i18n"]["en"]["name"] for i in wfm.items_cached() if i["slug"] == slug), slug)
    t = api("GET", f"/orders/item/{slug}/top")["data"]["sell"]
    return [{"user": o["user"]["ingameName"], "status": o["user"]["status"], "platinum": o["platinum"], "quantity": o.get("quantity", 1),
             "whisper": f'/w {o["user"]["ingameName"]} Hi! I want to buy: "{name}" for {o["platinum"]} platinum. (warframe.market)'} for o in t[:6]]

def progress_view():
    rows = features.prime_progress(wfm.items_cached())
    for s in rows:
        cost, unknown = 0, 0
        for p in s["parts"]:
            p["price"] = (PRICES.get(key(p["slug"], None, None)) or {}).get("sell") if p["slug"] else None
            if p["have"] < p["need"]:
                if p["price"] is None: unknown += 1
                else: cost += p["price"] * (p["need"] - p["have"])
        s["missing_cost"], s["unpriced"] = cost, unknown
        s["set_price"] = (PRICES.get(key(s["set_slug"], None, None)) or {}).get("sell") if s["set_slug"] else None
    return rows

def sets_view():
    """Set manager: primes you hold completely (or all but one part) in tradable form, set price versus selling the parts one by one."""
    out = []
    for s in progress_view():
        short = s["total"] - s["tradable"]                          # crafted components can't be traded
        if short > 1 or not s["set_slug"]: continue
        parts = [p for p in s["parts"] if p["slug"]]
        pp = [p["price"] * p["need"] for p in parts if p["price"] is not None]
        parts_sum = sum(pp) if len(pp) == len(parts) and parts else None
        miss = [p for p in s["parts"] if p["tradable"] < p["need"]]
        cost = sum(p["price"] * (p["need"] - p["tradable"]) for p in miss if p["price"] is not None)
        row = {"name": s["name"], "set_slug": s["set_slug"], "set_price": s["set_price"], "parts_sum": parts_sum, "complete": short == 0,
               "missing": [p["name"] + (" (yours is crafted)" if p["have"] > p["tradable"] else "") for p in miss], "missing_cost": cost, "advice": ""}
        if row["complete"] and s["set_price"] is not None and parts_sum is not None:
            row["advice"] = "sell as a set" if s["set_price"] >= parts_sum else "sell the parts separately"
            row["gain"] = abs(s["set_price"] - parts_sum)
        elif not row["complete"] and s["set_price"] is not None and all(p["price"] is not None for p in miss):
            row["advice"] = "buy the missing part, then sell the set" if s["set_price"] - cost > (parts_sum or 0) else ""
            row["gain"] = s["set_price"] - cost
        out.append(row)
    return sorted(out, key=lambda r: (not r["complete"], -(r.get("gain") or 0)))

def sets_prices():
    ks = []
    for s in progress_view():
        if s["total"] - s["tradable"] > 1 or not s["set_slug"]: continue
        ks += [key(p["slug"], None, None) for p in s["parts"] if p["slug"]] + [key(s["set_slug"], None, None)]
    queue_prices(list(dict.fromkeys(ks))); return PROG["total"]

def analytics():
    """Trading analytics from the trades the log recorded. A trade with platinum on one side is a sale or a purchase;
    its platinum is split across the items by quantity (the log doesn't price items separately)."""
    items, partners, days = {}, {}, {}
    for t in trades.load():
        got_p, gave_p = trades.plat(t["got"]), trades.plat(t["gave"])
        sold = [i for i in t["gave"] if i["name"].lower() != "platinum"]; bought = [i for i in t["got"] if i["name"].lower() != "platinum"]
        day = time.strftime("%Y-%m-%d", time.localtime(t["t"])); d = days.setdefault(day, {"day": day, "earned": 0, "spent": 0, "trades": 0}); d["trades"] += 1
        p = partners.setdefault(t["partner"], {"partner": t["partner"], "trades": 0, "earned": 0, "spent": 0}); p["trades"] += 1
        if got_p and sold and not gave_p:
            n = sum(i["qty"] for i in sold); d["earned"] += got_p; p["earned"] += got_p
            for i in sold:
                r = items.setdefault(i["name"], {"name": i["name"], "sold": 0, "revenue": 0, "bought": 0, "spent": 0}); r["sold"] += i["qty"]; r["revenue"] += got_p * i["qty"] / n
        elif gave_p and bought and not got_p:
            n = sum(i["qty"] for i in bought); d["spent"] += gave_p; p["spent"] += gave_p
            for i in bought:
                r = items.setdefault(i["name"], {"name": i["name"], "sold": 0, "revenue": 0, "bought": 0, "spent": 0}); r["bought"] += i["qty"]; r["spent"] += gave_p * i["qty"] / n
    rows = []
    for r in items.values():
        r["revenue"] = round(r["revenue"]); r["spent"] = round(r["spent"])
        r["avg_sell"] = round(r["revenue"] / r["sold"], 1) if r["sold"] else None
        r["avg_buy"] = round(r["spent"] / r["bought"], 1) if r["bought"] else None
        r["profit"] = r["revenue"] - r["spent"] if r["sold"] and r["bought"] else None   # only meaningful when you both bought and sold it
        rows.append(r)
    ds = sorted(days.values(), key=lambda x: x["day"]); earned = sum(d["earned"] for d in ds); spent = sum(d["spent"] for d in ds)
    nd = len(ds) or 1
    return {"items": sorted(rows, key=lambda r: -r["revenue"]), "partners": sorted(partners.values(), key=lambda r: -(r["earned"] + r["spent"]))[:15],
            "days": ds[-30:], "earned": earned, "spent": spent, "net": earned - spent, "trades": sum(d["trades"] for d in ds), "per_day": round(earned / nd, 1),
            "best_day": max(ds, key=lambda d: d["earned"]) if ds else None}


# ---------- rivens: your rivens vs the market, a finder, and a sniper ----------
import riven
def riv_meta():
    with LOCK: return riven.meta()
RIV = {"state": "idle", "done": 0, "total": 0, "rows": None, "ts": 0, "msg": ""}
RIVS = {"hits": [], "seen": {}, "primed": set(), "last": 0}
_RCACHE = {}
def riv_listings(slug):
    c = _RCACHE.get(slug)
    if c and time.time() - c[0] < 600: return c[1]
    with LOCK: rows = riven.auctions(slug)
    _RCACHE[slug] = (time.time(), rows); return rows

def riv_mine():
    m = riv_meta(); inv = inventory.load()[0]
    return riven.my_rivens(inv.get("Upgrades", []), m)

def run_riven_compare():
    RIV.update(state="running", done=0, total=0, msg="")
    try:
        rows = riv_mine(); todo = [r for r in rows if r.get("weapon_slug")]; RIV["total"] = len(todo)
        for r in rows: r["cmp"] = None
        for r in todo:
            try:
                with LOCK: ex = riven.auctions(r["weapon_slug"], [x["slug"] for x in r["pos"]], r["neg"][0]["slug"] if r["neg"] else None, not r["neg"])   # the 100 cheapest rarely include your exact stats
                base = riv_listings(r["weapon_slug"]); r["cmp"] = riven.compare(r, ex + [a for a in base if a["id"] not in {e["id"] for e in ex}])
            except Exception as e: LOG.warning("Riven lookup for %s failed: %s", r["weapon"], str(e)[:120])
            RIV["done"] += 1
        RIV.update(state="done", rows=rows, ts=time.time())
    except Exception as e: RIV.update(state="error", msg=str(e)[:200]); LOG.exception("Riven compare failed")

def riv_search(q):
    pos = [x for x in (q.get("pos") or "").split(",") if x]; mx = int(q["max"]) if (q.get("max") or "").isdigit() else None
    with LOCK: rows = riven.auctions(q["weapon"], pos, q.get("neg") or None, q.get("noneg") == "1", mx)
    if q.get("online") == "1": rows = [a for a in rows if a["status"] in ("ingame", "online")]
    wname = next((w["name"] for w in riv_meta()["weapons"] if w["slug"] == q["weapon"]), q["weapon"])
    wt = next((w["type"] for w in riv_meta()["weapons"] if w["slug"] == q["weapon"]), None)
    for a in rows: a["whisper"] = riven.whisper(a, wname); riven.grade_listing(a, wt)
    return rows[:40]

def riv_watch_loop():
    """Every 2 minutes: look for new rivens matching each saved watch. A watch's first pass only records what is already listed."""
    while True:
        try:
            names = {w["slug"]: w["name"] for w in riv_meta()["weapons"]}; types = {w["slug"]: w["type"] for w in riv_meta()["weapons"]}
            for w in riven.load_watches():
                with LOCK: rows = riven.auctions(w["weapon"], w.get("pos") or [], w.get("neg") or None, bool(w.get("noneg")), w.get("max") or None)
                seen = RIVS["seen"].setdefault(w["id"], set()); first = w["id"] not in RIVS["primed"]
                for a in rows:
                    if a["id"] in seen: continue
                    seen.add(a["id"])
                    if first or (w.get("online", True) and a["status"] not in ("ingame", "online")): continue
                    a["whisper"] = riven.whisper(a, names.get(a["weapon"], a["weapon"])); a["t"] = time.time(); a["watch"] = w["id"]
                    riven.grade_listing(a, types.get(a["weapon"]))
                    RIVS["hits"].insert(0, a); del RIVS["hits"][60:]
                    log_action("riven sniper", names.get(a["weapon"], a["weapon"]), f'{a["price"]}p from {a["user"]}', True, "sniper")
                    notifier.toast("Riven: " + names.get(a["weapon"], a["weapon"]), f'{a["price"]}p, {a["user"]} ({a["status"]})')
                RIVS["primed"].add(w["id"])
            RIVS["last"] = time.time()
        except Exception: LOG.exception("Riven sniper check failed")
        time.sleep(120)


def pace_preview():
    """What each slider level would do to the listings you could make now, from cached prices (nothing is fetched).
    Buyers are a model, not a measurement: an item's market sales are shared among sellers, and the more sellers are cheaper than
    you (or tied with you), the smaller your share. Figures are relative to level 1."""
    r = rules(); d = r["defaults"]; al = r.get("autolist", {}); floor = al.get("min_price", {}); items = []
    for h in holdings():
        if h["sell_qty"] <= 0 or h["protected"] or not h["tradable"] or not h["per_day"] or h["cat"] == "relics" and not al.get("list_relics"): continue
        sells = PRICES.get(key(h["slug"], h["rank"], h["subtype"]), {}).get("sells")
        if not sells: continue
        avg = avg_sold(h["slug"], h["rank"], h["subtype"]); prices = {n: wfm.pace_price(sells, d, n, avg) for n in wfm.PACE}
        if prices[1] >= floor.get(h["cat"], 0): items.append((h, sells, prices))
    share = lambda p, sells: 1 / (1 + sum(x < p for x in sells) + 0.5 * sum(x == p for x in sells))
    items.sort(key=lambda t: -slot_value(t[2][1], t[0]["sell_qty"], t[0]["per_day"])); items = items[:int(al.get("order_limit", 100))]
    sums = {}
    for n in wfm.PACE:
        w = [(h["per_day"] * share(p[n], s), p[n]) for h, s, p in items]
        sums[n] = (sum(x for x, _ in w), sum(x * price for x, price in w))
    b1, p1 = sums[1]
    levels = [{"level": n, "buyers": round(100 * b / b1) if b1 else 0, "plat": round(100 * pl / p1) if p1 else 0, "per_sale": round(pl / b, 1) if b else 0} for n, (b, pl) in sums.items()]
    mid = sorted((t for t in items if 5 <= t[2][1] <= 40), key=lambda t: -t[0]["per_day"])[:5]
    return {"levels": levels, "items": len(items), "trades_per_day": inventory.load()[0].get("PlayerLevel"),
            "examples": [{"name": h["name"] + (f' (rank {h["rank"]})' if h["rank"] else ""), "prices": p} for h, s, p in mid]}

def filters_view():
    """Everything the Autolist filters tab shows: effective values, rules.toml values, which ones you changed, and your Not for sale items."""
    base = rules_file(); ov = get_settings().get("filters", {}); eff = rules()
    names = {i["slug"]: i["i18n"]["en"]["name"] for i in wfm.items_cached()}
    held = {nfs_key(h["slug"], h["rank"], h["subtype"]): h["count"] for h in inventory.holdings(wfm.items_cached())}
    nfs = []
    for k in get_settings().get("not_for_sale", []):
        slug, rank, sub = (k.split("|") + [None, None])[:3]
        nfs.append({"key": k, "name": names.get(slug, slug), "rank": None if rank in (None, "null") else int(rank), "subtype": None if sub in (None, "null") else sub, "count": held.get(k, 0)})
    return {"fields": [{"path": p, "kind": kd, "min": lo, "max": hi, "label": lb, "value": _dig(eff, p), "default": _dig(base, p), "changed": p in ov} for p, kd, lo, hi, lb in FILTER_FIELDS],
            "enabled": eff.get("autolist", {}).get("enabled", False), "not_for_sale": sorted(nfs, key=lambda x: x["name"].lower())}

# ---------- autolist: one plan covering new listings, repricing and removing bad listings ----------
PING = {"last": 0, "bye": 0}      # the open page pings every few seconds; the desktop launcher quits when they stop
def on_trade(t):
    """A trade completed: lower or remove the matching sell listing(s). Returns True when handled (nothing more to retry)."""
    gave = [i for i in t["gave"] if i["name"].lower() != "platinum"]
    if not gave: return True
    try: inv_t = os.path.getmtime(inventory.INV)
    except OSError: inv_t = 0
    if inv_t > t["t"] + 20:                           # inventory was read after this trade, so the normal sold-item check covers it
        return True
    if not os.environ.get("WFM_JWT"): return False     # log in, then it catches up
    orders = [o for o in my_orders_view() if o["type"] == "sell"]
    for g in gave:
        cand = [o for o in orders if o["name"].lower() == g["name"].lower()
                and (g["rank"] is None or o["rank"] is None or o["rank"] == g["rank"]) and (not g["sub"] or o["subtype"] == g["sub"])]
        who = f'{g["name"]} to {t["partner"]}'
        if len(cand) != 1:
            log_action("trade: listing not changed", who, "no matching listing" if not cand else f"{len(cand)} listings could match, so none was touched", False, "trade log"); continue
        o = cand[0]; left = o["quantity"] - g["qty"]
        try:
            if left <= 0: api("DELETE", f"/order/{o['id']}", auth=True); log_action("removed listing", o["name"], f'sold {g["qty"]} to {t["partner"]}', True, "trade log")
            else: api("PATCH", f"/order/{o['id']}", {"quantity": left}, auth=True); log_action("lowered quantity", o["name"], f'{o["quantity"]} -> {left}, sold {g["qty"]} to {t["partner"]}', True, "trade log")
            o["quantity"] = left
        except Exception as e: log_action("trade: update failed", who, str(e)[:140], False, "trade log"); return False
    return True

def trades_loop():
    """Every 20 s: read new completed trades from Warframe's log and update your listings for what you sold."""
    last = None
    while True:
        try:
            p = trades.LOGS[-1]; sig = (os.path.getmtime(p), os.path.getsize(p)) if os.path.exists(p) else None
            meta = trades.meta(); pending = [x for x in trades.load() if x["id"] not in set(meta["handled"])]
            if sig != last or pending:
                last = sig
                for nt in trades.refresh():
                    LOG.info("Trade completed with %s: gave %s, got %s", nt["partner"], ", ".join(f'{i["name"]} x{i["qty"]}' for i in nt["gave"]), ", ".join(f'{i["name"]} x{i["qty"]}' for i in nt["got"]))
                meta = trades.meta()
                for x in trades.load():
                    if x["id"] in set(meta["handled"]): continue
                    if on_trade(x): meta["handled"].append(x["id"]); trades.save_meta(meta)
        except Exception as e: log_action("trade check failed", "trade log", str(e)[:140], False, "trade log")
        time.sleep(20)

def watchdog(srv, exit=lambda: os._exit(0), poll=2):
    """Desktop launcher: quit when the page is gone. It closed (10 s grace covers a reload) or stopped pinging for 2.5 minutes
    (a minimised window only pings about once a minute)."""
    started = time.time()
    while True:
        time.sleep(poll); now = time.time()
        if not PING["last"]:
            if now - started > 90: LOG.info("No window opened - stopping the app"); srv.shutdown(); exit(); return
            continue
        if (PING["bye"] > PING["last"] and now - PING["bye"] > 10) or now - PING["last"] > 150:
            LOG.info("Window closed - stopping the app"); srv.shutdown(); exit(); return

AUTO = {"state": "idle", "plan": [], "done": 0, "total": 0, "msg": "", "results": [], "last": None, "round": 0, "rounds": 0, "wait": 0, "stop": False}
AUTO_LOCK = threading.Lock()
MAX_CREATES = 40          # per run, so a first run can't flood your order list

def _pd_note(pd): return "" if pd is None else (", no recent sales" if pd == 0 else f", ~{pd:g} sold/day market-wide")

def autolist_plan(optimize=False):
    """Compare what you hold, what you have listed and live market prices. Returns rows; nothing is changed."""
    r = rules(); al = r.get("autolist", {}); d = r["defaults"]; floor = al.get("min_price", {})
    hs = holdings(); all_orders = my_orders_view(); orders = [o for o in all_orders if o["type"] == "sell"]
    held = {(h["slug"], h["rank"], h["subtype"]): h["count"] for h in hs}
    sellable = {(h["slug"], h["rank"], h["subtype"]): h["sell_qty"] for h in hs}   # holdings minus the copies kept back (autolist.keep)
    skip_relics = not al.get("list_relics", False)          # relics rarely sell and are worth more cracked: never list them, remove existing listings
    relic_slugs = {i["slug"] for i in wfm.items_cached() if "relic" in i.get("tags", [])}
    prot = {h["slug"] for h in hs if h["protected"]}
    nfs_held = {(h["slug"], h["rank"], h["subtype"]) for h in hs if h["nfs"]}
    listed = {(o["slug"], o["rank"], o["subtype"]) for o in orders}
    ids = {i["slug"]: i["id"] for i in wfm.items_cached()}
    rows = []; AUTO["total"] = len(orders); AUTO["done"] = 0
    need = [o["slug"] for o in orders if o["visible"]] + [h["slug"] for h in hs if h["sell_qty"] > 0 and not h["protected"] and h["tradable"]]
    stale = [sl for sl in dict.fromkeys(need) if sl not in DEMAND or time.time() - DEMAND[sl]["ts"] > 6 * 3600][:120]
    if stale: AUTO["msg"] = f"Checking how often {len(stale)} item(s) sell…"
    for sl in stale: demand_fetch(sl)
    if stale: demand_save()
    def add(**k): rows.append({"id": len(rows), "flag": "", **k})
    tr = tracked_slugs()
    for o in orders:                                        # existing listings: remove / fix / reprice
        AUTO["done"] += 1
        if o["slug"] not in tr: continue                    # sets etc.: can't tell from inventory, so leave alone
        kk = (o["slug"], o["rank"], o["subtype"]); have = held.get(kk, 0)
        base = dict(name=o["name"], slug=o["slug"], rank=o["rank"], subtype=o["subtype"], order_id=o["id"], cur=o["platinum"], qty=o["quantity"])
        if skip_relics and o["slug"] in relic_slugs: add(action="delete", note="relics are better cracked than sold", **base); continue
        if not o["visible"]: continue                       # hidden listings: use the hidden-listings review
        if o["slug"] in prot: add(action="delete", note="its prime isn't built", **base); continue
        if have <= 0: add(action="delete", note="you no longer hold it", **base); continue
        spare = sellable.get(kk, have)
        if kk in nfs_held: add(action="delete", note="marked Not for sale", **base); continue
        if spare <= 0: add(action="delete", note=f"you hold {have}, keeping {have - spare} back (autolist.keep)", **base); continue
        if spare < o["quantity"]: add(action="qty", new=spare, note=f"you hold {have}, keeping {have - spare} back, listed {o['quantity']}", **base); continue
        try: new, rr, note = api_target(o, r)
        except Exception as e: add(action="skip", note="price lookup failed: " + str(e)[:60], **base); continue
        if new is None or new == o["platinum"]: continue
        row = dict(action="reprice", new=new, note="", **base)
        if abs(new - o["platinum"]) > rr["max_change"]: row["flag"] = f"change of {new - o['platinum']:+d}p is over max_change ({rr['max_change']}p)"
        add(**row)
    n_new = 0; unpriced = 0
    for h in hs:                                            # sellable holdings with no listing yet
        kk = (h["slug"], h["rank"], h["subtype"])
        if kk in listed or h["protected"] or not h["tradable"] or h["sell_qty"] <= 0 or skip_relics and h["cat"] == "relics": continue
        if h["suggest"] is None: unpriced += 1; continue
        if h["below_floor"]: continue
        pd = per_day(h["slug"], h["rank"], h["subtype"])
        add(action="create", name=h["name"], slug=h["slug"], rank=h["rank"], subtype=h["subtype"], order_id=None, cur=None,
            new=h["suggest"], qty=h["sell_qty"], pd=pd, score=slot_value(h["suggest"], h["sell_qty"], pd), note=h["cat"] + _pd_note(pd))
    rows.sort(key=lambda x: ({"delete": 0, "qty": 1, "reprice": 2, "create": 3}.get(x["action"], 9), -(x.get("score") if x.get("score") is not None else (x.get("new") or 0) * (x.get("qty") or 1))))
    # warframe.market caps how many orders one account can have (100 by default), so only plan creates that fit
    limit = int(al.get("order_limit", 100)); free = max(0, limit - len(all_orders) + sum(1 for x in rows if x["action"] == "delete"))
    creates = [x for x in rows if x["action"] == "create"]; AUTO["capped"] = max(0, len(creates) - free)
    left = creates[free:]
    if AUTO["capped"]: rows = [x for x in rows if x["action"] != "create"] + creates[:free]
    AUTO["swaps"] = 0
    if optimize and left:                                   # listing optimiser: swap low-value listings for better ones that didn't fit
        gone = {x["order_id"] for x in rows if x["action"] == "delete"}
        by_oid = {x["order_id"]: x for x in rows if x.get("order_id")}
        val = slot_value                                    # price x units likely to sell in a week (demand-aware)
        mine = []
        for o in orders:
            if o["id"] in gone or not o["visible"] or o["slug"] not in tr: continue
            x = by_oid.get(o["id"]); p = (x or {}).get("new") if x and x["action"] == "reprice" else o["platinum"]
            q = x["new"] if x and x["action"] == "qty" else o["quantity"]
            pd = per_day(o["slug"], o["rank"], o["subtype"]); mine.append((val(p, q, pd), o, p, q, pd))
        mine.sort(key=lambda t: t[0]); lo = 0
        for c in sorted(left, key=lambda c: -c["score"]):
            cv = c["score"]
            if lo >= len(mine): break
            ev, o, p, q, opd = mine[lo]
            if cv < ev * 1.5 or cv - ev < 8: break         # not clearly better: leave it, to avoid churning your listings
            rows = [x for x in rows if x.get("order_id") != o["id"]]
            rows.append(dict(id=0, flag="", action="delete", name=o["name"], slug=o["slug"], rank=o["rank"], subtype=o["subtype"], order_id=o["id"], cur=o["platinum"], qty=o["quantity"],
                             note=f"swap out: worth ~{ev}p a week{_pd_note(opd)}; making room for {c['name']} (~{cv}p a week)"))
            rows.append(c); lo += 1; AUTO["swaps"] += 1
        AUTO["capped"] = max(0, len(left) - AUTO["swaps"])
        rows.sort(key=lambda x: ({"delete": 0, "qty": 1, "reprice": 2, "create": 3}.get(x["action"], 9), -(x.get("new") or 0) * (x.get("qty") or 1)))
    for i, x in enumerate(rows): x["id"] = i
    return rows, unpriced

def autolist_run_plan(optimize=False):
    if not AUTO_LOCK.acquire(blocking=False): return False
    try:
        AUTO.update(state="planning", plan=[], msg="Checking live prices for your listings…", results=[])
        rows, unpriced = autolist_plan(optimize)
        from collections import Counter as _C
        LOG.info("Autolist plan built: %s; %d sellable item(s) skipped for lack of a price", dict(_C(x["action"] for x in rows)) or "nothing to do", unpriced)
        AUTO.update(state="ready", plan=rows, msg=" ".join(filter(None, [f"{unpriced} sellable item(s) have no price yet, so they were skipped. Fetch prices on the Inventory tab and plan again." if unpriced else "",
                  f"Optimiser: {AUTO['swaps']} low-value listing(s) will be swapped out for better ones (untick both rows of a swap to skip it)." if AUTO.get("swaps") else "",
                  f"You're at warframe.market's limit of {int(rules().get('autolist', {}).get('order_limit', 100))} listings, so {AUTO['capped']} more item(s) didn't fit; the most valuable were kept. Remove low-value or hidden listings to make room." if AUTO.get("capped") else ""])))
    except Exception as e:
        AUTO.update(state="idle", msg="Planning failed: " + str(e)[:160]); LOG.exception("Autolist planning failed")
    finally: AUTO_LOCK.release()
    return True

def autolist_exec(row):
    ids = {i["slug"]: i["id"] for i in wfm.items_cached()}
    bulk = {i["slug"] for i in wfm.items_cached() if i.get("bulkTradable")}
    a = row["action"]
    if a == "delete": api("DELETE", f"/order/{row['order_id']}", auth=True)
    elif a == "qty": api("PATCH", f"/order/{row['order_id']}", {"quantity": int(row["new"])}, auth=True)
    elif a == "reprice": api("PATCH", f"/order/{row['order_id']}", {"platinum": int(row["new"])}, auth=True)
    elif a == "create":
        body = {"itemId": ids[row["slug"]], "type": "sell", "platinum": int(row["new"]), "quantity": int(row["qty"]), "visible": True}
        if row["rank"] is not None: body["rank"] = row["rank"]
        if row["subtype"]: body["subtype"] = row["subtype"]
        if row["slug"] in bulk: body["perTrade"] = 1      # the market requires this for relics and arcanes
        api("POST", "/order", body, auth=True)

def autolist_apply(selected):
    """Apply the ticked rows as a queue of rounds with a short cooldown between them (settings: round_size, round_pause in rules.toml)."""
    if not rules().get("autolist", {}).get("enabled", False): AUTO["msg"] = "Autolist is switched off in rules.toml."; return
    if not os.environ.get("WFM_JWT"): AUTO["msg"] = "Log in first."; return
    if not AUTO_LOCK.acquire(blocking=False): return
    try:
        al = rules().get("autolist", {}); size = max(5, int(al.get("round_size", 25))); pause = max(0, int(al.get("round_pause", 8)))
        src = AUTO.get("source", "manual")
        rows = [x for x in AUTO["plan"] if x["id"] in selected]      # already ordered: removals, quantity fixes, reprices, then new listings
        if src == "auto":                                           # unattended runs stay small
            n = 0; keep = []
            for x in rows:
                if x["action"] == "create":
                    n += 1
                    if n > MAX_CREATES: continue
                keep.append(x)
            rows = keep
        chunks = [rows[i:i + size] for i in range(0, len(rows), size)]
        AUTO.update(state="applying", done=0, total=len(rows), results=[], round=0, rounds=len(chunks), wait=0, stop=False)
        tried = set(); ok = 0; full = False; stopped = False
        for r, chunk in enumerate(chunks, 1):
            AUTO["round"] = r
            for x in chunk:
                if AUTO["stop"]: stopped = True; break
                if full and x["action"] == "create": continue
                kind = {"create": "listed", "reprice": "repriced", "delete": "removed listing", "qty": "lowered quantity"}.get(x["action"], x["action"])
                detail = {"create": f'{x["qty"]} at {x.get("new")}p', "reprice": f'{x["cur"]}p -> {x.get("new")}p', "delete": x["note"], "qty": f'{x["qty"]} -> {x.get("new")} ({x["note"]})'}.get(x["action"], "")
                tried.add(x["id"])
                try: autolist_exec(x); ok += 1; log_action(kind, x["name"], detail, True, src)
                except Exception as e:
                    AUTO["results"].append(f'{x["name"]}: {str(e)[:140]}'); log_action(kind + " failed", x["name"], str(e)[:140], False, src)
                    if x["action"] == "create" and "exceededOrderLimit" in str(e) and "Same" not in str(e):
                        full = True; AUTO["results"].append("Listing limit reached: the remaining new listings were left for later. Make room, then build a new plan.")
                AUTO["done"] += 1
            if stopped: break
            if r < len(chunks):                                      # cooldown between rounds
                for left in range(pause, 0, -1):
                    AUTO["wait"] = left
                    if AUTO["stop"]: break
                    time.sleep(1)
                AUTO["wait"] = 0
                if AUTO["stop"]: stopped = True; break
        left_rows = [x for x in AUTO["plan"] if x["id"] not in tried]
        fails = len(AUTO["results"])
        LOG.info("Autolist applied (%s): %d change(s) made, %d problem(s)%s", src, ok, fails, ", stopped early" if stopped else "")
        AUTO.update(state="ready" if left_rows else "idle", plan=left_rows, wait=0, last={"t": time.time(), "ok": ok, "failed": fails},
                    msg=f"{ok} change(s) made on warframe.market" + (f", {fails} problem(s)" if fails else "") + (". Stopped early; the rest are still in the plan." if stopped else "."))
    finally: AUTO_LOCK.release()

def autolist_loop():
    """Optional: every 30 minutes, apply the unflagged parts of the plan. Needs the 'run automatically' switch AND autolist.enabled."""
    time.sleep(120)
    while True:
        try:
            if get_settings().get("auto_run") and os.environ.get("WFM_JWT") and rules().get("autolist", {}).get("enabled", False) and AUTO["state"] == "idle":
                hs = holdings(); ks = [key(h["slug"], h["rank"], h["subtype"]) for h in hs if h["sell_qty"] > 0 and not h["protected"]]
                queue_prices(ks)
                for _ in range(120):
                    if PROG["done"] >= PROG["total"]: break
                    time.sleep(5)
                if autolist_run_plan():
                    AUTO["source"] = "auto"
                    try: autolist_apply({x["id"] for x in AUTO["plan"] if not x["flag"] and x["action"] != "skip"})
                    finally: AUTO["source"] = "manual"
        except Exception as e: AUTO["msg"] = "Auto run failed: " + str(e)[:120]; LOG.exception("Automatic autolist run failed")
        time.sleep(1800)

# ---------- fissure rewards ----------
import fissure, statistics

def fissure_price(slug):
    t = wfm.call("GET", f"/orders/item/{slug}/top")["data"]["sell"]      # not api(): that queues behind the global lock, so lookups ran one at a time
    live = [o["platinum"] for o in t if o["user"]["status"] in ("ingame", "online")][:3] or [o["platinum"] for o in t][:3]
    it = next((i for i in wfm.items_cached() if i["slug"] == slug), {})
    return {"plat": int(statistics.median(live)) if live else None, "ducats": it.get("ducats")}

def fissure_test():
    """Pop the overlay with sample cards so you can see how it looks without running a fissure."""
    fissure.STATE.update(state="ready", t=time.time(), id=fissure.STATE["id"] + 1, mine="Lavos Prime Blueprint", msg="This is a test card, not a real reward screen.",
        items=[dict(name="Lavos Prime Blueprint", plat=6, ducats=45, mine=True), dict(name="Perigale Prime Stock", plat=4, ducats=15),
               dict(name="Forma Blueprint", plat=None, note="not tradable"), dict(name="Voruna Prime Systems Blueprint", plat=18, ducats=100)], best=3)

# ---------- HTTP ----------
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, body, ctype="application/json", nonce=None):
        b = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Type", ctype)
        # Only our own <script> blocks (they carry the nonce) may run, so text from other players can't execute even if it isn't escaped.
        csp = "default-src 'none'; connect-src 'self'; img-src 'self' data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        self.send_header("Content-Security-Policy", csp + (f"; script-src 'nonce-{nonce}'" if nonce else ""))
        for k, v in (("X-Frame-Options", "DENY"), ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"), ("Cache-Control", "no-store")):
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def _ok_secret(self): return secrets.compare_digest(self.headers.get("X-Secret", "").encode(), SECRET.encode())
    def _ok_host(self): return self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self._ok_host(): return self._send(403, {"error": "bad host"})
        u = urlparse(self.path); q = {k: v[0] for k, v in parse_qs(u.query).items()}
        # reads need the secret too: any website can otherwise call them (/api/bye would close the app)
        if u.path.startswith("/api/") and not self._ok_secret(): return self._send(403, {"error": "This page is out of date. Reload it."})
        try:
            if u.path == "/":
                nonce = secrets.token_urlsafe(16)
                html = open(os.path.join(HERE, "index.html"), encoding="utf-8").read().replace("<script>", f'<script nonce="{nonce}">').replace("__SECRET__", SECRET)
                return self._send(200, html.encode(), "text/html; charset=utf-8", nonce)
            if u.path == "/api/state":
                hs = holdings(); r = rules()
                return self._send(200, {"holdings": hs, "progress": PROG, "token": bool(os.environ.get("WFM_JWT")), "user": USER["name"],
                    "saved": os.path.exists(TOKEN_FILE), "sync": SYNC, "gamedata": {**GD, "age": gamedata.age_days()},
                    "autolist": r.get("autolist", {}).get("enabled", False), "log_path": LOGFILE, "settings": get_settings(),
                    "value": sum(h["value"] or 0 for h in hs if not h["protected"] and not h["nfs"]),
                    "inventory_time": os.path.getmtime(inventory.INV) if os.path.exists(inventory.INV) else 0})
            if u.path == "/api/ducats": return self._send(200, ducats_view())
            if u.path == "/api/flips": return self._send(200, {**FLIP, "share": FLIP_SHARE, "limit": int(rules().get("autolist", {}).get("order_limit", 100)), "enabled": rules().get("autolist", {}).get("enabled", False), "token": bool(os.environ.get("WFM_JWT"))})
            if u.path == "/api/factions": return self._send(200, FACTION)
            if u.path == "/api/autolist/filters": return self._send(200, filters_view())
            if u.path == "/api/autolist/pace": return self._send(200, pace_preview())
            if u.path == "/api/fissure":
                return self._send(200, {**{k: v for k, v in fissure.STATE.items()}, "history": fissure.history(40), "overlay": get_settings().get("fissure_overlay", True)})
            if u.path == "/api/orders": return self._send(200, my_orders_view())
            if u.path == "/api/trades":
                tl = trades.load(); meta = trades.meta(); by = {}
                for x in tl:
                    d = by.setdefault(x["partner"], {"partner": x["partner"], "n": 0, "sold": 0, "bought": 0, "last": 0})
                    d["n"] += 1; d["sold"] += trades.plat(x["got"]); d["bought"] += trades.plat(x["gave"]); d["last"] = max(d["last"], x["t"])
                return self._send(200, {"trades": list(reversed(tl))[:300], "partners": sorted(by.values(), key=lambda d: -d["last"]),
                                        "repped": meta["repped"], "log_found": os.path.exists(trades.LOGS[-1])})
            if u.path == "/api/analytics": return self._send(200, analytics())
            if u.path == "/api/sets": return self._send(200, {"rows": sets_view(), "progress": PROG, "enabled": rules().get("autolist", {}).get("enabled", False)})
            if u.path == "/api/rivens":
                m = riv_meta()
                return self._send(200, {"weapons": [{"slug": w["slug"], "name": w["name"]} for w in m["weapons"]], "attrs": [{"slug": a["slug"], "name": a["name"]} for a in m["attrs"]],
                                        "mine": RIV["rows"] if RIV["rows"] is not None else riv_mine(), "compared": RIV["rows"] is not None, "job": {k: RIV[k] for k in ("state", "done", "total", "msg", "ts")},
                                        "watches": riven.load_watches(), "hits": RIVS["hits"], "last_check": RIVS["last"]})
            if u.path == "/api/rivens/search": return self._send(200, riv_search(q))
            if u.path == "/api/rivens/grade":
                wt = next((w["type"] for w in riv_meta()["weapons"] if w["slug"] == q["weapon"]), None)
                st = [{"slug": x.split(":")[0], "value": float(x.split(":")[1]), "neg": x.split(":")[2] == "1"} for x in (q.get("s") or "").split(",") if x.count(":") == 2]
                return self._send(200, riven.grade_listing({"stats": st, "rank": int(q.get("rank") or 8), "weapon": q["weapon"]}, wt))
            if u.path == "/api/snipe": return self._send(200, SNIPE)
            if u.path == "/api/log": return self._send(200, read_log())
            if u.path == "/api/cleanup": import cleanup; return self._send(200, {"items": cleanup.find(os.getpid())})
            if u.path == "/api/ping": PING["last"] = time.time(); return self._send(200, {"ok": True})
            if u.path == "/api/bye": PING["bye"] = time.time(); return self._send(200, {"ok": True})
            if u.path == "/api/autolist":
                return self._send(200, {**{k: v for k, v in AUTO.items() if k != "plan"}, "plan": AUTO["plan"], "enabled": rules().get("autolist", {}).get("enabled", False),
                                        "token": bool(os.environ.get("WFM_JWT")), "auto_run": bool(get_settings().get("auto_run")), "max_creates": MAX_CREATES, "pricing": PROG})
            if u.path == "/api/progress": return self._send(200, progress_view())
            if u.path == "/api/wts": return self._send(200, sellers_for(q["slug"]))
            if u.path == "/api/hidden": return self._send(200, hidden_plan())
            if u.path == "/api/sync": return self._send(200, sync_plan())
            if u.path == "/api/scan": return self._send(200, SCAN)
            if u.path == "/api/world": return self._send(200, worldstate())
            if u.path == "/api/relics":
                items = wfm.items_cached()
                rows = features.relic_planner(items, lambda sl: (PRICES.get(key(sl, None, None)) or {}).get("sell"))
                return self._send(200, {"rows": rows, "progress": PROG})
            if u.path == "/api/checklist": return self._send(200, notes.checklist())
            if u.path == "/api/notes": return self._send(200, notes.notes())
            if u.path == "/api/notify":
                return self._send(200, {"rules": notifier.merged(get_settings().get("notify")), "history": NOTIF["history"]})
            if u.path == "/api/foundry": return self._send(200, features.foundry())
            if u.path == "/api/mastery": return self._send(200, features.mastery())
            if u.path == "/api/stats": return self._send(200, features.stats())
            if u.path == "/api/buyers":
                rk = int(q["rank"]) if q.get("rank") not in (None, "", "null") else None
                return self._send(200, buyers_for(q["slug"], rk, q.get("subtype") or None))
        except Exception as e:
            LOG.warning("Request %s failed: %s", self.path, str(e)[:200]); return self._send(500, {"error": str(e)[:300]})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._ok_host() or not self._ok_secret():
            return self._send(403, {"error": "forbidden"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 <= n <= 2_000_000: return self._send(413, {"error": "request too large"})
            b = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(b, dict): raise ValueError
        except ValueError: return self._send(400, {"error": "bad request"})
        try:
            if self.path == "/api/token":
                try: name = connect(b.get("token"), bool(b.get("remember")))
                except ValueError as e: return self._send(400, {"error": str(e)})
                return self._send(200, {"user": name, "plan": sync_plan()})
            if self.path == "/api/token/forget":
                disconnect(); return self._send(200, {"ok": True})
            tok = os.environ.get("WFM_JWT")
            if self.path == "/api/prices":
                hs = [h for h in holdings() if h["tradable"] and not h["protected"]
                      and (not b.get("cat") or h["cat"] == b["cat"]) and h["sell_qty"] > 0]
                queue_prices([key(h["slug"], h["rank"], h["subtype"]) for h in hs][:b.get("limit", 150)])
                return self._send(200, {"queued": PROG["total"]})
            if self.path == "/api/ducats/prices":                    # no 150 cap: one click prices every spare tradable part
                queue_prices(list(dict.fromkeys(key(h["slug"], None, None) for h in ducats_view()["rows"] if h["slug"] and h["spare"])))
                return self._send(200, {"queued": PROG["total"]})
            if self.path == "/api/relics/prices":
                items = wfm.items_cached()
                own = {r["slug"] for r in features.relic_planner(items, lambda sl: None)}
                drops = features.relic_drops(items)
                sl = sorted({d["slug"] for r in own for d in drops.get(r, []) if d["slug"]})
                queue_prices([key(x, None, None) for x in sl])
                return self._send(200, {"queued": PROG["total"], "items": len(sl)})
            if self.path == "/api/scan/run":
                if SCAN["state"] != "running": threading.Thread(target=run_scan, daemon=True).start()
                return self._send(200, {"ok": True})
            if self.path == "/api/favorite":
                s = get_settings(); f = set(s.get("favorites", [])); k = b["key"]
                f.symmetric_difference_update({k}); s["favorites"] = sorted(f); set_settings(s)
                return self._send(200, {"fav": k in f})
            if self.path == "/api/notforsale":
                st = get_settings(); f = set(st.get("not_for_sale", [])); k = b["key"]
                if "on" in b: (f.add if b["on"] else f.discard)(k)
                else: f.symmetric_difference_update({k})
                st["not_for_sale"] = sorted(f); set_settings(st)
                return self._send(200, {"nfs": k in f})
            if self.path == "/api/autolist/filters":
                st = get_settings()
                if b.get("reset"): st.pop("filters", None)
                else:
                    try: st["filters"] = clean_filters(b.get("values", {}))
                    except ValueError as e: return self._send(400, {"error": str(e)})
                set_settings(st); LOG.info("Autolist filters %s", "reset to rules.toml" if b.get("reset") else "saved: " + json.dumps(st["filters"]))
                return self._send(200, filters_view())
            if self.path == "/api/checklist/toggle": notes.toggle(b["id"]); return self._send(200, {"ok": True})
            if self.path == "/api/checklist/add": notes.add(b.get("text"), b.get("period")); return self._send(200, {"ok": True})
            if self.path == "/api/checklist/delete": notes.remove(b["id"]); return self._send(200, {"ok": True})
            if self.path == "/api/notes/save": return self._send(200, {"id": notes.save_note(b.get("id"), b.get("title"), b.get("body"))})
            if self.path == "/api/notes/delete": notes.delete_note(b["id"]); return self._send(200, {"ok": True})
            if self.path == "/api/notify/save":
                st = get_settings(); st["notify"] = notifier.merged(b); set_settings(st); NOTIF["primed"] = False
                return self._send(200, {"ok": True})
            if self.path == "/api/notify/test":
                return self._send(200, {"shown": notifier.toast("Tenno Ledger", "Notifications are working.")})
            if self.path == "/api/gamedata":
                threading.Thread(target=run_gamedata, daemon=True).start(); return self._send(200, {"started": True})
            if self.path == "/api/inventory/sync":
                threading.Thread(target=run_inventory_sync, daemon=True).start()
                return self._send(200, {"started": True})
            if self.path == "/api/flips/run":
                threading.Thread(target=run_flips, daemon=True).start(); return self._send(200, {"ok": True})
            if self.path == "/api/factions/run":
                threading.Thread(target=run_factions, daemon=True).start(); return self._send(200, {"ok": True})
            if self.path == "/api/flips/buy":
                if not rules().get("autolist", {}).get("enabled", False): return self._send(400, {"error": "autolist.enabled is false in rules.toml"})
                lim = int(rules().get("autolist", {}).get("order_limit", 100))
                if len(my_orders_view()) >= lim: return self._send(400, {"error": f"You're at the {lim}-listing limit. Remove a listing first."})
                it = next(i for i in wfm.items_cached() if i["slug"] == b["slug"])
                body = {"itemId": it["id"], "type": "buy", "platinum": int(b["platinum"]), "quantity": int(b.get("quantity", 1)), "visible": True}
                if b.get("rank") is not None: body["rank"] = b["rank"]
                if b.get("subtype"): body["subtype"] = b["subtype"]
                if it.get("bulkTradable"): body["perTrade"] = 1
                r = api("POST", "/order", body, auth=True); log_action("buy order placed", it["i18n"]["en"]["name"], f'{body["quantity"]} at {body["platinum"]}p (flip)'); return self._send(200, r)
            if self.path == "/api/cleanup":
                import cleanup; done = cleanup.kill(cleanup.find(os.getpid())); LOG.info("Cleanup stopped %d leftover process(es): %s", len(done), ", ".join(f'{x["what"]} {x["pid"]}' for x in done) or "none")
                return self._send(200, {"stopped": done})
            if self.path == "/api/fissure/test": fissure_test(); return self._send(200, {"ok": True})
            if self.path == "/api/settings":
                s = get_settings(); s.update({k: bool(v) for k, v in b.items() if k in ("auto_sync", "auto_inv", "auto_run", "fissure_overlay")})
                set_settings(s); return self._send(200, s)
            if self.path == "/api/trades/rep":
                m = trades.meta(); n = b["name"]
                if b.get("done") and n not in m["repped"]: m["repped"].append(n)
                if not b.get("done") and n in m["repped"]: m["repped"].remove(n)
                trades.save_meta(m); return self._send(200, {"ok": True})
            if self.path == "/api/snipe/run":
                threading.Thread(target=run_snipe, daemon=True).start(); return self._send(200, {"ok": True})
            if not tok: return self._send(400, {"error": "WFM_JWT isn't set in the terminal that started the server"})
            if self.path == "/api/autolist/prices":
                ks = [key(h["slug"], h["rank"], h["subtype"]) for h in holdings() if h["sell_qty"] > 0 and not h["protected"] and h["tradable"]]
                queue_prices(ks); return self._send(200, {"queued": PROG["total"], "items": len(ks)})
            if self.path == "/api/autolist/plan":
                if AUTO["state"] in ("planning", "applying"): return self._send(200, {"ok": True})
                threading.Thread(target=autolist_run_plan, args=(bool(b.get("optimize")),), daemon=True).start(); return self._send(200, {"ok": True})
            if self.path == "/api/autolist/stop": AUTO["stop"] = True; return self._send(200, {"ok": True})
            if self.path == "/api/autolist/apply":
                if AUTO["state"] not in ("ready", "idle") or not AUTO["plan"]: return self._send(400, {"error": "Plan first."})
                threading.Thread(target=autolist_apply, args=({int(i) for i in b.get("ids", [])},), daemon=True).start(); return self._send(200, {"ok": True})
            if self.path == "/api/order/create":
                if not rules().get("autolist", {}).get("enabled", False):
                    return self._send(400, {"error": "autolist.enabled is false in rules.toml"})
                body = {"itemId": next(i["id"] for i in wfm.items_cached() if i["slug"] == b["slug"]),
                        "type": "sell", "platinum": int(b["platinum"]), "quantity": int(b["quantity"]), "visible": True}
                if b.get("rank") is not None: body["rank"] = b["rank"]
                if b.get("subtype"): body["subtype"] = b["subtype"]
                if any(i["slug"] == b["slug"] and i.get("bulkTradable") for i in wfm.items_cached()): body["perTrade"] = 1
                return self._send(200, api("POST", "/order", body, auth=True))
            if self.path == "/api/order/update":
                r = api("PATCH", f"/order/{b['id']}", {"platinum": int(b["platinum"])}, auth=True); log_action("repriced", b.get("name") or b["id"], f'-> {int(b["platinum"])}p'); return self._send(200, r)
            if self.path == "/api/progress/prices":
                rows = features.prime_progress(wfm.items_cached())
                ks = [key(p["slug"], None, None) for s in rows for p in s["parts"] if p["slug"] and p["have"] < p["need"]]
                ks += [key(s["set_slug"], None, None) for s in rows if s["set_slug"]]
                queue_prices(list(dict.fromkeys(ks))); return self._send(200, {"queued": PROG["total"]})
            if self.path == "/api/rivens/compare":
                if RIV["state"] != "running": threading.Thread(target=run_riven_compare, daemon=True).start()
                return self._send(200, {"ok": True})
            if self.path == "/api/rivens/watch":
                w = riven.load_watches(); n = max([x["id"] for x in w], default=0) + 1
                w.append({"id": n, "weapon": b["weapon"], "pos": b.get("pos") or [], "neg": b.get("neg") or "", "noneg": bool(b.get("noneg")), "max": int(b["max"]) if b.get("max") else None, "online": bool(b.get("online", True))})
                riven.save_watches(w); return self._send(200, {"ok": True})
            if self.path == "/api/rivens/unwatch":
                riven.save_watches([x for x in riven.load_watches() if x["id"] != int(b["id"])]); return self._send(200, {"ok": True})
            if self.path == "/api/sets/prices": return self._send(200, {"queued": sets_prices()})
            if self.path == "/api/hidden/apply":
                ids = set(b.get("ids") or []); done, failed = 0, []
                for row in hidden_plan(ids):
                    if row["problem"] and not b.get("force"): failed.append(f'{row["name"]}: {row["problem"]}'); continue
                    price = row["new"] if row["new"] is not None else row["current"]
                    try: api("PATCH", f"/order/{row['id']}", {"platinum": int(price), "visible": True}, auth=True); done += 1; log_action("shown again", row["name"], f'{row["current"]}p -> {price}p', True, "manual")
                    except Exception as e: failed.append(f'{row["name"]}: {str(e)[:120]}'); log_action("show failed", row["name"], str(e)[:120], False, "manual")
                return self._send(200, {"done": done, "failed": failed})
            if self.path == "/api/order/delete":
                r = api("DELETE", f"/order/{b['id']}", auth=True); log_action("removed listing", b.get("name") or b["id"], "deleted by you"); return self._send(200, r)
            if self.path == "/api/sync/apply":
                apply_sync(sync_plan(), "manual"); return self._send(200, {"ok": True})
        except Exception as e:
            LOG.warning("Request %s failed: %s", self.path, str(e)[:200]); return self._send(500, {"error": str(e)[:300]})
        self._send(404, {"error": "not found"})

if __name__ == "__main__":
    LOG.info("Tenno Ledger started")
    load_saved_token()
    if (gamedata.age_days() or 99) > 7: threading.Thread(target=run_gamedata, daemon=True).start()
    threading.Thread(target=price_worker, daemon=True).start()
    threading.Thread(target=auto_sync_loop, daemon=True).start()
    threading.Thread(target=auto_inv_loop, daemon=True).start()
    threading.Thread(target=autolist_loop, daemon=True).start()
    threading.Thread(target=trades_loop, daemon=True).start()
    threading.Thread(target=notify_loop, daemon=True).start()
    threading.Thread(target=riv_watch_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    print(f"Dashboard: http://127.0.0.1:{PORT}   (Ctrl+C to stop)")
    if "--no-browser" not in sys.argv: webbrowser.open(f"http://127.0.0.1:{PORT}")
    srv.serve_forever()
