"""warframe.market repricer. Dry-run by default; --apply to write.

Auth: put your own session JWT in env var WFM_JWT (never in this file/chat).
"""
import argparse, json, os, subprocess, sys, time, tomllib

BASE = "https://api.warframe.market/v2"
_last = [0.0]

def call(method, path, body=None, auth=False, scheme="Bearer"):
    wait = 0.4 - (time.time() - _last[0])          # ~2.5 req/s, be polite
    if wait > 0: time.sleep(wait)
    h = {"Accept": "application/json", "Content-Type": "application/json",
         "Language": "en", "Platform": "pc", "Crossplay": "true"}
    if auth:
        tok = os.environ.get("WFM_JWT")
        if not tok: sys.exit("Set WFM_JWT to your session token first.")
        h["Authorization"] = f"{scheme} {tok}"
    # curl.exe is used for transport: Python's Windows cert lookup picks an expired
    # Let's Encrypt cross-sign for this host. Verification stays ON.
    # Headers go via a stdin config so the token never shows in the process list.
    cfg = "".join(f'header = "{k}: {v}"\n' for k, v in h.items())
    cmd = ["curl.exe", "-sS", "--max-time", "20", "-X", method, "-K", "-",
           "-w", "\n%{http_code}", BASE + path]
    if body is not None: cmd += ["--data-binary", json.dumps(body)]
    for attempt in range(4):
        _last[0] = time.time()
        p = subprocess.run(cmd, input=cfg, capture_output=True, text=True, encoding="utf-8", errors="replace")
        out, _, code = p.stdout.rpartition("\n")
        if code == "429": time.sleep(2 ** attempt); continue
        if not code.startswith("2"):
            raise RuntimeError(f"{method} {path} -> {code or p.stderr.strip()} {out[:200]!r}")
        return json.loads(out) if out.strip() else {}
    raise RuntimeError(f"{method} {path}: rate limited")

def my_orders(scheme):
    return call("GET", "/orders/my", auth=True, scheme=scheme)["data"]

def slug_map():
    return {i["id"]: i["slug"] for i in call("GET", "/items")["data"]}

def top_orders(slug, rank=None, subtype=None):
    q = [f"{k}={v}" for k, v in (("rank", rank), ("subtype", subtype)) if v is not None]
    return call("GET", f"/orders/item/{slug}/top" + ("?" + "&".join(q) if q else ""))["data"]

def stats_volume(slug, days=14):
    """Trades per day over the last `days` days, per (rank, refinement). Uses the older public v1 statistics endpoint (v2 has none)."""
    wait = 0.4 - (time.time() - _last[0])
    if wait > 0: time.sleep(wait)
    _last[0] = time.time()
    p = subprocess.run(["curl.exe", "-sS", "--max-time", "20", "-H", "Platform: pc", "-H", "Language: en",
                        f"https://api.warframe.market/v1/items/{slug}/statistics"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    rows = json.loads(p.stdout)["payload"]["statistics_closed"]["90days"]
    cut = time.strftime("%Y-%m-%d", time.gmtime(time.time() - days * 86400)); tot = {}; val = {}
    for r in rows:
        if r["datetime"][:10] >= cut:
            k = (r.get("mod_rank"), r.get("subtype")); v = r.get("volume", 0)
            tot[k] = tot.get(k, 0) + v; val[k] = val.get(k, 0) + v * (r.get("wa_price") or r.get("avg_price") or 0)
    return [{"rank": k[0], "subtype": k[1], "per_day": round(v / days, 2), "price": round(val[k] / v, 1) if v else None} for k, v in tot.items()]

# the selling-pace slider: (undercut the cheapest seller?, % asked above the cheapest). 1 = most buyers ... 5 = most plat per sale
PACE = {1: (True, 0), 2: (False, 0), 3: (False, 10), 4: (False, 20), 5: (False, 35)}

def reference_price(rivals, avg=None):
    """The seller price to price against: normally the cheapest. A single seller far below the next one (25%+ and 2p+ cheaper, and
    well under the recent average sold price) is ignored, so one dumper doesn't drag your price down. Needs 3+ sellers to judge."""
    rivals = sorted(rivals); low = rivals[0]
    if len(rivals) < 3 or rivals[1] - low < 2 or low > rivals[1] * 0.75 or (avg and low >= avg * 0.85): return low
    return int(max(low, min(rivals[1], -(-avg * 110 // 100)))) if avg else rivals[1]     # don't jump far past what it actually sells for

def pace_price(rivals, r, level=1, avg=None):
    """Price for a listing given the other online sellers' prices, at a slider level. Above the cheapest (levels 3-5) it never
    goes past 150% of the recent average sold price, and never below the cheapest seller. A lone lowball is ignored."""
    low = reference_price(rivals, avg); under, prem = PACE.get(int(level or 1), PACE[1])
    new = low - (r["undercut"] if under else 0)
    if prem:
        new = int(low * (1 + prem / 100) + 0.5)
        if avg: new = max(low, min(new, -(-avg * 150 // 100)))        # ceil
    return int(max(new, r["min_price"]))

def target(slug, order, rules, rank=None, subtype=None, avg=None):
    r = {**rules["defaults"], **rules.get("items", {}).get(slug, {})}
    top = top_orders(slug, rank, subtype)["sell"]
    mine = order["id"]
    rivals = [o["platinum"] for o in top if o["id"] != mine]
    if not rivals: return None, r, "no competing sellers"
    return pace_price(rivals, r, rules.get("autolist", {}).get("pace", 1), avg), r, ""

def protected_slugs(rules):
    """Prime parts whose parent frame/weapon you have NOT built (from Kronos data)."""
    if not rules.get("protect", {}).get("unbuilt_prime_parts", True): return {}, {}
    import inventory
    rows = inventory.prime_parts(items_cached())
    return {r["slug"] for r in rows if r["built"] is False}, {r["slug"]: r for r in rows}

def cmd_reprice(a, rules):
    ids = slug_map(); prot, _ = protected_slugs(rules)
    for o in my_orders(a.scheme):
        if o["type"] != "sell": continue
        slug = ids.get(o["itemId"], o["itemId"])
        if slug in prot:
            print(f"PROTECT {slug:32} {o['platinum']}p listed but its prime is NOT built - consider deleting"); continue
        new, r, note = target(slug, o, rules)
        cur = o["platinum"]
        if new is None or new == cur:
            print(f"keep   {slug:32} {cur}p {note}"); continue
        if abs(new - cur) > r["max_change"]:
            print(f"FLAG   {slug:32} {cur}p -> {new}p exceeds max_change, skipped"); continue
        print(f"{'APPLY' if a.apply else 'would'}  {slug:32} {cur}p -> {new}p")
        if a.apply:
            call("PATCH", f"/order/{o['id']}", {"platinum": new}, auth=True, scheme=a.scheme)

def items_cached():
    """warframe.market item catalog, cached 12h next to this script."""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".items_cache.json")
    if os.path.exists(p) and time.time() - os.path.getmtime(p) < 43200:
        return json.load(open(p))
    d = call("GET", "/items")["data"]; json.dump(d, open(p, "w")); return d

def cmd_list(a, rules):
    """List spare items (prime parts, relics, mods, arcanes) you don't already have an order for."""
    import inventory
    al = rules.get("autolist", {})
    if a.apply and not al.get("enabled", False):
        sys.exit("autolist.enabled is false in rules.toml - set it true to create orders.")
    items = items_cached(); by_slug = {i["slug"]: i["id"] for i in items}
    ids = slug_map()
    listed = {(ids.get(o["itemId"]), o.get("rank"), o.get("subtype"))
              for o in my_orders(a.scheme) if o["type"] == "sell"}
    keep, floor = al.get("keep", {}), al.get("min_price", {})
    n = 0
    for h in inventory.holdings(items):
        cat, slug = h["cat"], h["slug"]
        if a.only and cat not in a.only: continue
        if h["built"] is False: continue                         # protected prime part
        if slug not in by_slug: print(f"skip   {slug:34} not tradable/unknown"); continue
        qty = h["count"] - keep.get(cat, 0)
        if qty <= 0: continue
        rank = h["rank"] if h["rank"] is not None else None
        if (slug, rank, h["subtype"]) in listed: continue
        if a.limit and n >= a.limit: break
        price, rr, note = target(slug, {"id": ""}, rules, rank, h["subtype"])
        if price is None: print(f"skip   {slug:34} {note}"); continue
        if price < floor.get(cat, rr["min_price"]):
            continue                                            # below your floor for this category
        n += 1
        tag = f"r{rank}" if rank is not None else (h["subtype"] or "")
        print(f"{'LIST ' if a.apply else 'would'}  {cat:7} {slug:34} {tag:10} x{qty} @ {price}p")
        if a.apply:
            body = {"itemId": by_slug[slug], "type": "sell", "platinum": price,
                    "quantity": qty, "visible": True}
            if rank is not None: body["rank"] = rank
            if h["subtype"]: body["subtype"] = h["subtype"]
            if any(i["slug"] == slug and i.get("bulkTradable") for i in items_cached()): body["perTrade"] = 1
            call("POST", "/order", body, auth=True, scheme=a.scheme)

def cmd_scan(a, rules):
    """Flip ideas from live public data: set-vs-parts arbitrage and wide spreads."""
    items = items_cached(); by_id = {i["id"]: i for i in items}
    name = lambda i: i["i18n"]["en"]["name"]
    sets = [i for i in items if "set" in i.get("tags", []) and "prime" in i.get("tags", [])]
    recent = call("GET", "/orders/recent")["data"]
    active = {}
    for o in recent: active[o["itemId"]] = active.get(o["itemId"], 0) + 1
    # most recently traded sets (or sets with recently traded parts) first
    def heat(s):
        pre = s["slug"][:-len("_set")]
        return sum(c for k, c in active.items() if by_id.get(k, {}).get("slug", "").startswith(pre))
    sets.sort(key=heat, reverse=True)
    out = []
    for s in sets[:a.sets]:
        parts = call("GET", f"/item/{s['slug']}/set")["data"]["items"]
        cost, ok = 0, True
        for p in parts:
            if p["slug"] == s["slug"]: continue
            t = top_orders(p["slug"])["sell"]
            if not t: ok = False; break
            cost += t[0]["platinum"] * (p.get("quantityInSet") or 1)
        st = top_orders(s["slug"])
        if not ok or not st["sell"]: continue
        sell = st["sell"][0]["platinum"]; bid = max((o["platinum"] for o in st["buy"]), default=0)
        out.append((sell - cost, name(s), cost, sell, bid))
    print("SET ARBITRAGE (buy every part cheapest, sell the set just under the cheapest set):")
    print("  profit = cheapest set listing - sum of cheapest part listings; bid = best set buy order\n")
    for prof, n, cost, sell, bid in sorted(out, reverse=True)[:a.top]:
        print(f"  {prof:+4}p  {n:28} parts {cost:4}p -> set {sell:4}p (bid {bid}p)")
    print("\nRECENT SPREADS (items traded in the last 4h with both buyers and sellers):")
    by = {}
    for o in recent:
        k = (o["itemId"], o.get("rank"))
        d = by.setdefault(k, {"buy": [], "sell": []}); d[o["type"]].append(o["platinum"])
    rows = []
    for (iid, rk), d in by.items():
        if d["buy"] and d["sell"] and iid in by_id:
            rows.append((min(d["sell"]) - max(d["buy"]), name(by_id[iid]), rk, max(d["buy"]), min(d["sell"])))
    for sp, n, rk, b, s_ in sorted(rows, reverse=True)[:a.top]:
        print(f"  {sp:+4}p  {n:28} rank {rk}  best buy {b}p / best sell {s_}p")
    print("\nNot financial advice, just a snapshot: spreads close fast, and a listing only profits if it sells.")

def cmd_buyers(a, rules):
    """Online buyers for things you hold, with ready-to-paste whisper text. You paste it in-game."""
    import inventory
    items = items_cached(); name = {i["slug"]: i["i18n"]["en"]["name"] for i in items}
    al = rules.get("autolist", {}); keep, floor = al.get("keep", {}), al.get("min_price", {})
    shown = 0; queued = []
    for h in inventory.holdings(items):
        cat = h["cat"]
        if a.only and cat not in a.only: continue
        if h["built"] is False or h["count"] - keep.get(cat, 0) <= 0 or h["slug"] not in name: continue
        if a.limit and shown >= a.limit: break
        buys = [o for o in top_orders(h["slug"], h["rank"], h["subtype"])["buy"]
                if o["platinum"] >= floor.get(cat, 0) and o["user"]["status"] in ("ingame", "online")]
        if not buys: continue
        b = max(buys, key=lambda o: o["platinum"]); shown += 1
        msg = (f'/w {b["user"]["ingameName"]} Hi! I want to sell: "{name[h["slug"]]}" '
               f'for {b["platinum"]} platinum. (warframe.market)')
        print(f'{b["platinum"]:4}p  {name[h["slug"]]:30} {b["user"]["status"]:7} {msg}')
        if a.queue:
            line = f'/inv {b["user"]["ingameName"]}' if a.queue == "inv" else msg
            if line not in queued: queued.append(line)          # one invite per player
    if a.queue:
        open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "queue.txt"), "w", encoding="utf-8") \
            .write("\n".join(queued) + "\n")
        print(f"\nwrote {len(queued)} lines to queue.txt - now run: python chatkey.py")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["reprice", "list", "scan", "buyers"], nargs="?", default="reprice")
    ap.add_argument("--apply", action="store_true", help="actually write to warframe.market")
    ap.add_argument("--rules", default="rules.toml")
    ap.add_argument("--scheme", default="Bearer", help="Authorization scheme (Bearer or JWT)")
    ap.add_argument("--only", nargs="*", choices=["primes", "relics", "mods", "arcanes"], help="limit categories")
    ap.add_argument("--limit", type=int, default=0, help="stop after N items (list/buyers)")
    ap.add_argument("--queue", choices=["inv", "w"], help="buyers: write queue.txt for chatkey.py")
    ap.add_argument("--sets", type=int, default=40, help="scan: how many prime sets to check")
    ap.add_argument("--top", type=int, default=15, help="scan: rows to show")
    a = ap.parse_args()
    rules = tomllib.load(open(a.rules, "rb"))
    {"reprice": cmd_reprice, "list": cmd_list, "scan": cmd_scan, "buyers": cmd_buyers}[a.command](a, rules)

if __name__ == "__main__":
    main()
