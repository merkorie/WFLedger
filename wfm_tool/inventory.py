"""Reads Kronos data: which prime parts you hold, and whether you've built/owned their parent."""
import json, os, re

DATA = os.environ.get("KRONOS_DATA") or os.path.expandvars(r"%LOCALAPPDATA%\Cephalon Kronos\data")
INV = os.path.join(DATA, "user", "inventory.json")

def _j(p): return json.load(open(p, encoding="utf-8"))

def load():
    ex = lambda n: _j(os.path.join(DATA, "export", n))
    inv = _j(INV)
    names = ex("dict.en.json")
    meta = {}
    for f in ("ExportResources.json", "ExportWarframes.json", "ExportWeapons.json",
              "ExportSentinels.json", "ExportRecipes.json"):
        meta.update(ex(f))
    recipes = ex("ExportRecipes.json")
    parent_of = {}                      # component path -> path of the thing it builds
    for r in recipes.values():
        for ing in r.get("ingredients", []):
            parent_of.setdefault(ing["ItemType"], r["resultType"])
    return inv, names, meta, recipes, parent_of

def slugify(name):
    s = name.lower().replace("&", "and")
    s = re.sub(r"[^a-z0-9 ]", "", s)
    return re.sub(r"\s+", "_", s).strip("_")

def owned_paths(inv):
    out = {x["ItemType"] for x in inv.get("XPInfo", [])}      # ever ranked = built
    for k in ("Suits", "LongGuns", "Pistols", "Melee", "SpaceSuits", "SpaceGuns", "SpaceMelee",
              "Sentinels", "SentinelWeapons", "MechSuits", "KubrowPets", "MoaPets"):
        out |= {x["ItemType"] for x in inv.get(k, [])}
    return out

def part_vaulted(items, recipes):
    """{item path: True} for prime parts that only drop from vaulted relics (relic vaulted flag comes from warframe.market)."""
    ex = lambda n: _j(os.path.join(DATA, "export", n))
    rel, rew = ex("ExportRelics.json"), ex("ExportRewards.json")
    by_ref = {i["gameRef"]: bool(i.get("vaulted")) for i in items if i.get("gameRef")}
    seen = {}                                   # part path -> [relic vaulted flags]
    for path, r in rel.items():
        base = re.sub(r"(Bronze|Silver|Gold|Platinum)$", "", path)
        if base not in by_ref or path != base + "Bronze" and base + "Bronze" in rel: continue
        for pool in rew.get(r.get("rewardManifest"), []):
            for d in pool:
                p = d["type"].replace("/StoreItems", "", 1)
                for q in {p, recipes.get(p, {}).get("resultType", p)}:
                    seen.setdefault(q, []).append(by_ref[base])
    return {p: all(v) for p, v in seen.items()}

def prime_parts(items=None):
    """List of dicts: slug, count, parent path, built? for every prime part you hold."""
    inv, names, meta, recipes, parent_of = load()
    own = owned_paths(inv); rows = []
    vp = part_vaulted(items, recipes) if items else {}
    have = {}
    for src in ("MiscItems", "Recipes"):
        for x in inv.get(src, []): have[x["ItemType"]] = have.get(x["ItemType"], 0) + x["ItemCount"]
    by_result = {}
    for k, r in recipes.items(): by_result.setdefault(r.get("resultType"), []).append((k, r))
    def complete(parent):
        for k, r in by_result.get(parent, []):
            need = [i for i in r.get("ingredients", []) if "Prime" in i["ItemType"]]
            if need and have.get(k, 0) >= 1 and all(have.get(i["ItemType"], 0) >= i["ItemCount"] for i in need):
                return True
        return False
    def nm(path):
        key = meta.get(path, {}).get("name")
        return names.get(key) if key else None
    for src in ("MiscItems", "Recipes"):
        for x in inv.get(src, []):
            p, n = x["ItemType"], x["ItemCount"]
            if "Prime" not in p or "/Projections/" in p: continue
            if src == "MiscItems":
                if not (p.endswith("Component") or "/WeaponParts/" in p): continue
                name, parent = nm(p), parent_of.get(p)
            else:   # a prime blueprint: sold as "<X> Prime Blueprint"; parent is what it builds
                r = recipes.get(p, {}); parent = r.get("resultType")
                if not parent or not p.endswith(("PrimeBlueprint", "Blueprint")): continue
                if any(k in p for k in ("Chassis", "Helmet", "Systems", "Neuroptics", "Barrel",
                                        "Receiver", "Stock", "Blade", "Handle", "Link", "Grip")):
                    continue                # component blueprints aren't tradable as such
                pn = nm(parent); name = f"{pn} Blueprint" if pn else None
            if not name: continue
            if "/WarframeRecipes/" in p and p.endswith("Component"):
                name += " Blueprint"        # market lists frame parts as '<X> Chassis Blueprint'
            rows.append(dict(slug=slugify(name), name=name, count=n, parent=parent,
                             built=parent in own if parent else None,
                             set_complete=complete(parent) if parent else False,
                             vaulted=vp.get(p, False)))
    return rows

if __name__ == "__main__":
    rows = prime_parts()
    unk = [r for r in rows if r["built"] is None]
    prot = [r for r in rows if r["built"] is False]; free = [r for r in rows if r["built"]]
    print(f"{len(rows)} prime parts | sellable {len(free)} | protected {len(prot)} | unknown parent {len(unk)}")
    for r in prot[:6]: print("protect", r["slug"], r["count"])
    for r in free[:6]: print("sell   ", r["slug"], r["count"])
    for r in unk[:5]: print("unknown", r["slug"], r["count"])


REFINE = {"Bronze": "intact", "Silver": "exceptional", "Gold": "flawless", "Platinum": "radiant"}

def holdings(items):
    """Everything sellable: prime parts, relics, mods, arcanes.
    items = warframe.market /items data (matched to the game by exact gameRef)."""
    inv = _j(INV)
    by_ref = {i["gameRef"]: i for i in items if i.get("gameRef")}
    out = []
    for r in prime_parts(items):
        out.append(dict(cat="primes", slug=r["slug"], count=r["count"], built=r["built"],
                        rank=None, subtype=None, set_complete=r["set_complete"], vaulted=r["vaulted"]))
    for x in inv.get("MiscItems", []):
        p = x["ItemType"]
        if "/Projections/" not in p: continue
        m = re.match(r"(.*?)(Bronze|Silver|Gold|Platinum)$", p)
        if not m or m.group(1) not in by_ref: continue
        out.append(dict(cat="relics", slug=by_ref[m.group(1)]["slug"], count=x["ItemCount"],
                        built=None, rank=None, subtype=REFINE[m.group(2)]))
    agg = {}
    for x in inv.get("RawUpgrades", []):                       # unranked stacks (rank 0)
        i = by_ref.get(x["ItemType"])
        if i: agg[(i["slug"], 0)] = agg.get((i["slug"], 0), 0) + x["ItemCount"]
    for x in inv.get("Upgrades", []):                          # individually ranked copies
        i = by_ref.get(x["ItemType"])
        if not i or not i.get("maxRank"): continue
        try: lvl = json.loads(x.get("UpgradeFingerprint") or "{}").get("lvl", 0)
        except ValueError: continue
        if lvl == i["maxRank"]: agg[(i["slug"], lvl)] = agg.get((i["slug"], lvl), 0) + 1
    for (slug, rank), n in agg.items():
        tags = next(i for i in items if i["slug"] == slug).get("tags", [])
        cat = "arcanes" if "arcane_enhancement" in tags or slug.startswith(("arcane_", "virtuos_")) else "mods"
        out.append(dict(cat=cat, slug=slug, count=n, built=None, rank=rank, subtype=None))
    vault = {i["slug"]: bool(i.get("vaulted")) for i in items}
    for h in out:
        h["vaulted"] = h.get("vaulted") or vault.get(h["slug"], False); h.setdefault("set_complete", False)
    return out
