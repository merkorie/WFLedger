"""Foundry timers, mastery helper, and a trade/plat ledger built from Kronos inventory snapshots."""
import json, os, re, time
import inventory

HERE = os.path.dirname(os.path.abspath(__file__))
LEDGER = os.path.join(HERE, "ledger.jsonl")
FRAME_CATS = {"Suits", "SpaceSuits", "MechSuits"}

def _name(meta, names, path):
    k = meta.get(path, {}).get("name"); return names.get(k) if k else None

def foundry():
    inv, names, meta, recipes, _ = inventory.load()
    out = []
    for r in inv.get("PendingRecipes", []):
        res = recipes.get(r["ItemType"], {}).get("resultType", r["ItemType"])
        done = int(r["CompletionDate"]["$date"]["$numberLong"]) / 1000
        leaf = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", res.rsplit("/", 1)[-1])      # 'BryskoBlueprint' -> 'Brysko Blueprint'
        out.append({"name": _name(meta, names, res) or leaf,
                    "done_at": done, "ready": done <= time.time()})
    return sorted(out, key=lambda x: x["done_at"])

def mastery():
    """Every codex weapon/frame with status never / ranked / mastered (XP-based, approximate)."""
    inv, names, meta, *_ = inventory.load()
    ex = lambda n: json.load(open(os.path.join(inventory.DATA, "export", n), encoding="utf-8"))
    xp = {x["ItemType"]: x.get("XP", 0) for x in inv.get("XPInfo", [])}
    rows = []
    for f in ("ExportWarframes.json", "ExportWeapons.json", "ExportSentinels.json"):
        for path, v in ex(f).items():
            if v.get("excludeFromCodex") or v.get("codexSecret") or "masteryReq" not in v: continue
            if v.get("productCategory") not in FRAME_CATS and not v.get("totalDamage"): continue  # drops kitgun/zaw/moa parts
            nm = (names.get(v.get("name", "")) or path.rsplit("/", 1)[-1]).replace("<ARCHWING> ", "")
            cap = 900000 if v.get("productCategory") in FRAME_CATS else 450000
            x = xp.get(path)
            rows.append({"name": nm, "cat": v.get("productCategory", ""), "mr_req": v["masteryReq"],
                         "status": "never" if x is None else ("mastered" if x >= cap else "ranked")})
    rows.sort(key=lambda r: (r["status"] != "never", r["mr_req"], r["name"]))
    return rows

def snapshot(items):
    inv = inventory._j(inventory.INV)
    held = {}
    for h in inventory.holdings(items):
        k = f'{h["slug"]}|{h["rank"]}|{h["subtype"]}'; held[k] = held.get(k, 0) + h["count"]
    return {"t": time.time(), "plat": inv.get("PremiumCredits", 0), "ducats": inv.get("PrimeTokens", 0),
            "credits": inv.get("RegularCredits", 0), "held": held}

def record(items):
    """Append a snapshot if inventory changed; infer trades from item-down + plat-up (or the reverse)."""
    s = snapshot(items); last = None
    if os.path.exists(LEDGER):
        for line in open(LEDGER, encoding="utf-8"): last = line
    prev = json.loads(last) if last else None
    if prev and prev["held"] == s["held"] and prev["plat"] == s["plat"] and prev["ducats"] == s["ducats"]:
        return
    ev = None
    if prev and s["plat"] != prev["plat"]:
        lost = {k: prev["held"].get(k, 0) - s["held"].get(k, 0) for k in prev["held"] if prev["held"].get(k, 0) > s["held"].get(k, 0)}
        gained = {k: s["held"][k] - prev["held"].get(k, 0) for k in s["held"] if s["held"][k] > prev["held"].get(k, 0)}
        d = s["plat"] - prev["plat"]
        if d > 0 and lost: ev = {"kind": "sale", "plat": d, "items": lost}
        elif d < 0 and gained: ev = {"kind": "purchase", "plat": -d, "items": gained}
    s["event"] = ev
    open(LEDGER, "a", encoding="utf-8").write(json.dumps(s) + "\n")

def stats():
    rows = [json.loads(l) for l in open(LEDGER, encoding="utf-8")] if os.path.exists(LEDGER) else []
    ev = [dict(r["event"], t=r["t"]) for r in rows if r.get("event")]
    sales = [e for e in ev if e["kind"] == "sale"]; buys = [e for e in ev if e["kind"] == "purchase"]
    cur = rows[-1] if rows else None
    return {"snapshots": len(rows), "plat": cur["plat"] if cur else None, "ducats": cur["ducats"] if cur else None,
            "plat_earned": sum(e["plat"] for e in sales), "plat_spent": sum(e["plat"] for e in buys),
            "since": rows[0]["t"] if rows else None, "events": ev[-50:][::-1]}


# ---------- relic planner ----------
# Drop chance per item (%) by rarity for each refinement: 3 commons, 2 uncommons, 1 rare per relic.
CHANCE = {"intact": (25.33, 11.0, 2.0), "exceptional": (23.33, 13.0, 4.0),
          "flawless": (20.0, 17.0, 6.0), "radiant": (16.67, 20.0, 10.0)}
RARITY_I = {"COMMON": 0, "UNCOMMON": 1, "RARE": 2}

def _relic_ctx(items):
    inv, names, meta, recipes, parent_of = inventory.load()
    ex = lambda n: json.load(open(os.path.join(inventory.DATA, "export", n), encoding="utf-8"))
    return inv, recipes, parent_of, ex("ExportRelics.json"), ex("ExportRewards.json")

def relic_drops(items):
    """{relic slug: [ {path, slug, name, count, rarity, need_parent_unbuilt} ]} for every relic in the game data."""
    inv, recipes, parent_of, rel, rew = _relic_ctx(items)
    by_ref = {i["gameRef"]: i for i in items if i.get("gameRef")}
    own = inventory.owned_paths(inv)
    have = {}
    for src in ("MiscItems", "Recipes"):
        for x in inv.get(src, []): have[x["ItemType"]] = have.get(x["ItemType"], 0) + x["ItemCount"]
    out = {}
    for path, r in rel.items():
        if not path.endswith("Bronze"): continue                 # drops are identical across refinements
        base = path[:-len("Bronze")]
        if base not in by_ref: continue
        drops = []
        for pool in rew.get(r.get("rewardManifest"), []):
            for d in pool:
                p = d["type"].replace("/StoreItems", "", 1)
                it = by_ref.get(p)
                comp = recipes.get(p, {}).get("resultType", p)
                parent = parent_of.get(comp) or (comp if comp != p else None)
                need = bool(parent) and parent not in own and have.get(p, 0) + have.get(comp, 0) == 0
                drops.append({"slug": it["slug"] if it else None,
                              "name": it["i18n"]["en"]["name"] if it else p.rsplit("/", 1)[-1],
                              "count": d.get("itemCount", 1), "rarity": d.get("rarity", "COMMON"), "need": need})
        out[by_ref[base]["slug"]] = drops
    return out

def relic_planner(items, price):
    """Rows for each relic refinement you own. price(slug) -> lowest sell price or None."""
    drops = relic_drops(items)
    name = {i["slug"]: i["i18n"]["en"]["name"] for i in items}
    vault = {i["slug"]: bool(i.get("vaulted")) for i in items}
    rows = []
    for h in inventory.holdings(items):
        if h["cat"] != "relics" or h["slug"] not in drops: continue
        ch = CHANCE[h["subtype"]]; ds = drops[h["slug"]]; ev = 0; unpriced = 0; best = None; rare = None; evr = 0
        for d in ds:
            pr = price(d["slug"]) if d["slug"] else None
            if pr is None: unpriced += 1; pr = 0
            ev += ch[RARITY_I.get(d["rarity"], 0)] / 100 * pr * d["count"]
            evr += CHANCE["radiant"][RARITY_I.get(d["rarity"], 0)] / 100 * pr * d["count"]
            if best is None or pr * d["count"] > best[1]: best = (d["name"], pr * d["count"])
            if d["rarity"] == "RARE": rare = (d["name"], pr)
        rows.append({"relic": name[h["slug"]].replace(" Relic", ""), "slug": h["slug"], "refinement": h["subtype"], "owned": h["count"],
                     "ev": round(ev, 1), "ev_radiant": round(evr, 1), "best": best, "rare": rare, "unpriced": unpriced, "vaulted": vault.get(h["slug"], False),
                     "needed": [d["name"] for d in ds if d["need"]],
                     "drops": [{"name": d["name"], "rarity": d["rarity"], "price": price(d["slug"]) if d["slug"] else None, "need": d["need"]} for d in ds]})
    return rows

def drop_slugs(items):
    return sorted({d["slug"] for ds in relic_drops(items).values() for d in ds if d["slug"]})


# ---------- prime progress ----------
def prime_progress(items):
    """Every unbuilt prime you hold at least one part of: which parts you have, which are missing.
    "have" counts what you can build with, crafted components included. "tradable" counts only what can be sold:
    for a frame part that is the component blueprint, never the crafted component."""
    inv, names, meta, recipes, parent_of = inventory.load()
    own = inventory.owned_paths(inv)
    slugs = {i["slug"] for i in items}
    by_ref = {i["gameRef"]: i for i in items if i.get("gameRef") and not i["slug"].endswith("_set")}
    have = inventory.held_counts(inv); bps = inventory.component_blueprints(recipes)
    nm = lambda p: (names.get((meta.get(p) or {}).get("name") or "") or "").replace("<ARCHWING> ", "")
    out = []; seen = set()
    for bp, r in recipes.items():
        parent = r.get("resultType")
        ings = [i for i in r.get("ingredients", []) if "Prime" in i["ItemType"]]
        if not ings or "Prime" not in bp or not parent or parent in own or parent in seen: continue
        pname = nm(parent)
        if not pname: continue
        parts = [(bp, bp, f"{pname} Blueprint", 1)]            # (held as, sold as, name, need)
        for i in ings:
            path = i["ItemType"]; sold = bps.get(path, path); n = nm(path)
            if not n: break
            if sold != path: n += " Blueprint"
            parts.append((path, sold, n, i["ItemCount"]))
        else:
            rows = []
            for path, sold, name, need in parts:
                it = by_ref.get(sold); sl = inventory.slugify(name)
                t = have.get(sold, 0); crafted = have.get(path, 0) if path != sold else 0
                rows.append({"name": it["i18n"]["en"]["name"] if it else name, "slug": it["slug"] if it else sl if sl in slugs else None,
                             "need": need, "have": min(t + crafted, need), "tradable": min(t, need),
                             "spare": max(t - max(need - crafted, 0), 0)})       # copies you could sell and still build it
            if sum(x["have"] for x in rows) == 0: continue
            seen.add(parent)
            ssl = inventory.slugify(pname + " Set")
            out.append({"name": pname, "set_slug": ssl if ssl in slugs else None, "parts": rows,
                        "have": sum(x["have"] for x in rows), "tradable": sum(x["tradable"] for x in rows), "total": sum(x["need"] for x in rows)})
    out.sort(key=lambda s: (s["total"] - s["have"], -s["have"], s["name"]))
    return out
