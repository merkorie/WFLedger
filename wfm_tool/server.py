"""Local dashboard for your warframe.market + Kronos tools. Run:  python server.py
Binds to 127.0.0.1 only. Token comes from env var WFM_JWT (never stored on disk).
Every write needs the per-run secret embedded in the page, so other sites can't POST to it.
"""
import json, os, queue, secrets, sys, threading, time, tomllib, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import wfm, inventory, features

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = 8765
SECRET = secrets.token_urlsafe(16)
SCHEME = os.environ.get("WFM_SCHEME", "Bearer")
LOCK = threading.Lock()                       # wfm.call keeps global rate-limit state
rules = lambda: tomllib.load(open(os.path.join(HERE, "rules.toml"), "rb"))

def settings_path(): return os.path.join(HERE, "settings.json")
def get_settings():
    try: return json.load(open(settings_path()))
    except (OSError, ValueError): return {"auto_sync": False}
def set_settings(d): json.dump(d, open(settings_path(), "w"))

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

def clean_token(t):
    t = (t or "").strip()
    for p in ("Bearer ", "JWT ", "bearer ", "jwt "):
        if t.startswith(p): t = t[len(p):].strip()
    return t.strip('"').strip("'").strip()

def connect(token, remember):
    """Try the token with each header style; keep the one warframe.market accepts."""
    global SCHEME
    token = clean_token(token)
    if len(token) < 20 or " " in token: raise ValueError("that doesn't look like a token")
    os.environ["WFM_JWT"] = token
    for sch in ("Bearer", "JWT"):
        SCHEME = sch
        try:
            me = api("GET", "/me", auth=True)["data"]
            USER["name"] = me.get("ingameName") or me.get("slug") or "connected"
            if remember: open(TOKEN_FILE, "wb").write(dpapi(token.encode(), True))
            return USER["name"]
        except Exception as e:
            last = str(e)
    os.environ.pop("WFM_JWT", None); USER["name"] = None
    raise ValueError("warframe.market rejected the token (expired, or copied wrong)." + (" [" + last.split(" -> ")[1][:3] + "]" if " -> " in last else ""))

def disconnect():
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

def price_worker():
    while True:
        k = PQ.get()
        try:
            t = api("GET", f"/orders/item/{k[0]}/top" + _q(k[1], k[2]))["data"]
            PRICES[k] = {"sell": t["sell"][0]["platinum"] if t["sell"] else None,
                         "buy": max((o["platinum"] for o in t["buy"]), default=None),
                         "n_sell": len(t["sell"]), "ts": time.time()}
        except Exception as e:
            PRICES[k] = {"err": str(e)[:80], "ts": time.time()}
        PROG["done"] += 1
        if PQ.empty():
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
    d = r["defaults"]; out = []; favs = set(get_settings().get("favorites", []))
    for h in inventory.holdings(items):
        k = key(h["slug"], h["rank"], h["subtype"]); p = PRICES.get(k, {})
        qty = max(h["count"] - keep.get(h["cat"], 0), 0)
        sugg = None
        if p.get("sell") is not None:
            sugg = max(p["sell"] - d["undercut"], d["min_price"])
        out.append({**h, "name": name.get(h["slug"], h["slug"]), "tradable": h["slug"] in name,
                    "protected": h["built"] is False, "fav": f'{h["slug"]}|{"null" if h["rank"] is None else h["rank"]}|{"null" if h["subtype"] is None else h["subtype"]}' in favs, "sell_qty": qty, "sell": p.get("sell"),
                    "buy": p.get("buy"), "suggest": sugg,
                    "below_floor": sugg is not None and sugg < floor.get(h["cat"], 0),
                    "value": (p["sell"] or 0) * h["count"] if p.get("sell") is not None else None})
    return out

def my_orders_view():
    ids = {i["id"]: i for i in wfm.items_cached()}
    res = []
    for o in api("GET", "/orders/my", auth=True)["data"]:
        it = ids.get(o["itemId"], {}); slug = it.get("slug", o["itemId"])
        p = PRICES.get(key(slug, o.get("rank"), o.get("subtype")), {})
        res.append({"id": o["id"], "type": o["type"], "slug": slug, "platinum": o["platinum"],
                    "name": it.get("i18n", {}).get("en", {}).get("name", slug),
                    "quantity": o["quantity"], "rank": o.get("rank"), "subtype": o.get("subtype"),
                    "market_sell": p.get("sell")})
    return res

def sync_plan(orders=None):
    """Compare your sell orders to what you actually hold (a trade went through => you hold less)."""
    orders = orders if orders is not None else my_orders_view()
    held = {}
    for h in inventory.holdings(wfm.items_cached()):
        held[(h["slug"], h["rank"], h["subtype"])] = h["count"]
    plan = []
    for o in orders:
        if o["type"] != "sell": continue
        have = held.get((o["slug"], o["rank"], o["subtype"]), 0)
        if have < o["quantity"]:
            plan.append({"id": o["id"], "name": o["name"], "listed": o["quantity"], "have": have,
                         "action": "delete" if have <= 0 else "set_quantity"})
    return plan

def apply_sync(plan):
    for p in plan:
        if p["action"] == "delete": api("DELETE", f"/order/{p['id']}", auth=True)
        else: api("PATCH", f"/order/{p['id']}", {"quantity": p["have"]}, auth=True)

def auto_sync_loop():
    last = 0
    while True:
        try:
            m = os.path.getmtime(inventory.INV)
            if m != getattr(auto_sync_loop, "rec", 0):
                features.record(wfm.items_cached()); auto_sync_loop.rec = m
        except Exception: pass
        time.sleep(30)
        try:
            m = os.path.getmtime(inventory.INV)
            if m != last and get_settings().get("auto_sync") and os.environ.get("WFM_JWT"):
                if last: apply_sync(sync_plan())      # skip the very first look after startup
                last = m
            elif not last: last = m
        except Exception: pass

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
        SCAN["state"], SCAN["data"] = "error", {"error": str(e)[:200]}

def buyers_for(slug, rank, subtype):
    name = next((i["i18n"]["en"]["name"] for i in wfm.items_cached() if i["slug"] == slug), slug)
    t = api("GET", f"/orders/item/{slug}/top" + _q(rank, subtype))["data"]["buy"]
    return [{"user": o["user"]["ingameName"], "status": o["user"]["status"], "platinum": o["platinum"],
             "whisper": f'/w {o["user"]["ingameName"]} Hi! I want to sell: "{name}" for {o["platinum"]} platinum. (warframe.market)',
             "invite": f'/inv {o["user"]["ingameName"]}'} for o in t]

# ---------- HTTP ----------
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def _ok_host(self): return self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self._ok_host(): return self._send(403, {"error": "bad host"})
        u = urlparse(self.path); q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == "/":
                html = open(os.path.join(HERE, "index.html"), encoding="utf-8").read().replace("__SECRET__", SECRET)
                return self._send(200, html.encode(), "text/html; charset=utf-8")
            if u.path == "/api/state":
                hs = holdings(); r = rules()
                return self._send(200, {"holdings": hs, "progress": PROG, "token": bool(os.environ.get("WFM_JWT")), "user": USER["name"],
                    "saved": os.path.exists(TOKEN_FILE),
                    "autolist": r.get("autolist", {}).get("enabled", False), "settings": get_settings(),
                    "value": sum(h["value"] or 0 for h in hs if not h["protected"]),
                    "inventory_time": os.path.getmtime(inventory.INV)})
            if u.path == "/api/orders": return self._send(200, my_orders_view())
            if u.path == "/api/sync": return self._send(200, sync_plan())
            if u.path == "/api/scan": return self._send(200, SCAN)
            if u.path == "/api/foundry": return self._send(200, features.foundry())
            if u.path == "/api/mastery": return self._send(200, features.mastery())
            if u.path == "/api/stats": return self._send(200, features.stats())
            if u.path == "/api/buyers":
                rk = int(q["rank"]) if q.get("rank") not in (None, "", "null") else None
                return self._send(200, buyers_for(q["slug"], rk, q.get("subtype") or None))
        except Exception as e:
            return self._send(500, {"error": str(e)[:300]})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._ok_host() or self.headers.get("X-Secret") != SECRET:
            return self._send(403, {"error": "forbidden"})
        n = int(self.headers.get("Content-Length") or 0); b = json.loads(self.rfile.read(n) or b"{}")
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
            if self.path == "/api/scan/run":
                if SCAN["state"] != "running": threading.Thread(target=run_scan, daemon=True).start()
                return self._send(200, {"ok": True})
            if self.path == "/api/favorite":
                s = get_settings(); f = set(s.get("favorites", [])); k = b["key"]
                f.symmetric_difference_update({k}); s["favorites"] = sorted(f); set_settings(s)
                return self._send(200, {"fav": k in f})
            if self.path == "/api/settings":
                s = get_settings(); s.update({k: bool(v) for k, v in b.items() if k == "auto_sync"})
                set_settings(s); return self._send(200, s)
            if not tok: return self._send(400, {"error": "WFM_JWT isn't set in the terminal that started the server"})
            if self.path == "/api/order/create":
                if not rules().get("autolist", {}).get("enabled", False):
                    return self._send(400, {"error": "autolist.enabled is false in rules.toml"})
                body = {"itemId": next(i["id"] for i in wfm.items_cached() if i["slug"] == b["slug"]),
                        "type": "sell", "platinum": int(b["platinum"]), "quantity": int(b["quantity"]), "visible": True}
                if b.get("rank") is not None: body["rank"] = b["rank"]
                if b.get("subtype"): body["subtype"] = b["subtype"]
                return self._send(200, api("POST", "/order", body, auth=True))
            if self.path == "/api/order/update":
                return self._send(200, api("PATCH", f"/order/{b['id']}", {"platinum": int(b["platinum"])}, auth=True))
            if self.path == "/api/order/delete":
                return self._send(200, api("DELETE", f"/order/{b['id']}", auth=True))
            if self.path == "/api/sync/apply":
                apply_sync(sync_plan()); return self._send(200, {"ok": True})
        except Exception as e:
            return self._send(500, {"error": str(e)[:300]})
        self._send(404, {"error": "not found"})

if __name__ == "__main__":
    load_saved_token()
    threading.Thread(target=price_worker, daemon=True).start()
    threading.Thread(target=auto_sync_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    print(f"Dashboard: http://127.0.0.1:{PORT}   (Ctrl+C to stop)")
    if "--no-browser" not in sys.argv: webbrowser.open(f"http://127.0.0.1:{PORT}")
    srv.serve_forever()
