"""Foundry timers, mastery helper, and a trade/plat ledger built from Kronos inventory snapshots."""
import json, os, time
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
        out.append({"name": _name(meta, names, res) or res.rsplit("/", 1)[-1],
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
