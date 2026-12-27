"""Reads Kronos data: which prime parts you hold, and whether you've built/owned their parent."""
import json, os, re

_HERE = os.path.dirname(os.path.abspath(__file__))
_LOCAL = os.path.join(_HERE, "data")
_KRONOS = os.environ.get("KRONOS_DATA") or os.path.expandvars(r"%LOCALAPPDATA%\Cephalon Kronos\data")
# game data (names, recipes): our own copy if present, else Kronos's. Inventory: whichever is newer.
_has = lambda d: os.path.exists(os.path.join(d, "export", "dict.en.json"))
DATA = _KRONOS if _has(_KRONOS) and not _has(_LOCAL) else _LOCAL      # a new install downloads into _LOCAL
_cands = [p for p in (os.path.join(_LOCAL, "inventory.json"), os.path.join(_KRONOS, "user", "inventory.json")) if os.path.exists(p)]
INV = max(_cands, key=os.path.getmtime) if _cands else os.path.join(_LOCAL, "inventory.json")

def _j(p):
    try: return json.load(open(p, encoding="utf-8"))
    except FileNotFoundError: return {}      # new install: nothing synced or downloaded yet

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

def held_counts(inv):
    """{path: count} over the two inventory lists that hold parts: MiscItems (parts, crafted components) and Recipes (blueprints)."""
    have = {}
    for src in ("MiscItems", "Recipes"):
        for x in inv.get(src, []): have[x["ItemType"]] = have.get(x["ItemType"], 0) + x["ItemCount"]
    return have

def parent_path(path, recipes, parent_of):
    """The frame/weapon a held part goes into. A component blueprint builds a component, so look one step further."""
    result = recipes.get(path, {}).get("resultType")          # set when path is a blueprint
    if not result: return parent_of.get(path)
    return parent_of.get(result) if result.endswith("Component") else result

def set_parent(items, slug):
    """Parent by way of warframe.market's set, for primes newer than the game data."""
    return next((i["gameRef"] for i in items if i["slug"].endswith("_set") and i.get("gameRef") and slug.startswith(i["slug"][:-3])), None)

def component_blueprints(recipes):
    """{crafted component path: the blueprint that builds it}. A set is sold with the blueprints, not the crafted components."""
    out = {}
    for k, r in recipes.items():
        if r.get("resultType", "").endswith("Component"): out.setdefault(r["resultType"], k)
    return out

def prime_parts(items=None):
    """List of dicts: slug, count, parent path, built? for every tradable prime part you hold.
    Component blueprints are tradable; crafted components are not, so they are never returned."""
    inv, names, meta, recipes, parent_of = load()
    own = owned_paths(inv); rows = []
    items = items or []
    vp = part_vaulted(items, recipes) if items else {}
    by_ref = {i["gameRef"]: i for i in items if i.get("gameRef")}
    have = held_counts(inv)
    by_result = {}
    for k, r in recipes.items(): by_result.setdefault(r.get("resultType"), []).append((k, r))
    bps = component_blueprints(recipes)
    def complete(parent):
        for k, r in by_result.get(parent, []):
            need = [i for i in r.get("ingredients", []) if "Prime" in i["ItemType"]]
            if need and have.get(k, 0) >= 1 and all(have.get(bps.get(i["ItemType"], i["ItemType"]), 0) >= i["ItemCount"] for i in need):
                return True
        return False
    nm = lambda p: (names.get((meta.get(p) or {}).get("name") or "") or "").replace("<ARCHWING> ", "")
    for p, n in have.items():
        if "Prime" not in p or "/Projections/" in p or n <= 0: continue
        if p in by_result or "/WarframeRecipes/" in p and p.endswith("Component"): continue      # crafted: can't be traded
        it = by_ref.get(p); result = recipes.get(p, {}).get("resultType")
        if not (it or result or "/WeaponParts/" in p): continue
        name = it["i18n"]["en"]["name"] if it else nm(result) + " Blueprint" if nm(result) else nm(p)
        if not name: continue
        slug = it["slug"] if it else slugify(name)
        parent = parent_path(p, recipes, parent_of) or set_parent(items, slug)
        rows.append(dict(slug=slug, name=name, count=n, parent=parent,
                         built=parent in own if parent else None,
                         set_complete=complete(parent) if parent else False,
                         vaulted=vp.get(p, False)))
    return rows

def ducat_parts(items):
    """Everything you hold that Baro's kiosk takes, valued by the game data's primeSellingPrice.
    Unlike prime_parts() this includes crafted components (ducats only: they can't be traded, so no slug).
    A prime newer than the game data takes warframe.market's ducat value instead, marked from_market."""
    inv, names, meta, recipes, parent_of = load()
    own = owned_paths(inv); vp = part_vaulted(items, recipes)
    by_ref = {i["gameRef"]: i for i in items if i.get("gameRef")}
    built_from_bp = {r.get("resultType") for r in recipes.values()}
    nm = lambda p: (names.get((meta.get(p) or {}).get("name") or "") or "").replace("<ARCHWING> ", "")
    rows = []
    for p, n in held_counts(inv).items():
        it = by_ref.get(p); ducats = meta.get(p, {}).get("primeSellingPrice")
        from_market = not ducats and bool(it and it.get("ducats"))
        if from_market: ducats = it["ducats"]
        if not ducats or n <= 0: continue
        result = recipes.get(p, {}).get("resultType")          # set when p is a blueprint
        parent = parent_path(p, recipes, parent_of)
        if from_market and it: parent = set_parent(items, it["slug"]) or parent
        name = it["i18n"]["en"]["name"] if it else nm(p) or (nm(result) + " Blueprint" if nm(result) else p.rsplit("/", 1)[-1])
        rows.append(dict(name=name, slug=it["slug"] if it else None, count=n, ducats=ducats, crafted=p in built_from_bp, from_market=from_market,
                         built=parent in own if parent else None, vaulted=vp.get(p, False)))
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

_HEX = re.compile(r"^[0-9a-f]{24}$")

def equipped_ids(inv):
    """IDs of every mod/arcane currently slotted in any loadout (warframes, weapons, companions...)."""
    out = set()
    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k == "Upgrades" and isinstance(v, list): out.update(u for u in v if isinstance(u, str) and _HEX.match(u))
                else: walk(v)
        elif isinstance(o, list):
            for v in o: walk(v)
    for k, v in inv.items():
        if k not in ("Upgrades", "RawUpgrades"): walk(v)
    return out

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
    agg = {}; used = {}
    eq = equipped_ids(inv)
    for x in inv.get("RawUpgrades", []):                       # unranked stacks (rank 0)
        i = by_ref.get(x["ItemType"])
        if i: agg[(i["slug"], 0)] = agg.get((i["slug"], 0), 0) + x["ItemCount"]
    for x in inv.get("Upgrades", []):                          # individually ranked copies
        i = by_ref.get(x["ItemType"])
        if not i or not i.get("maxRank"): continue
        try: lvl = json.loads(x.get("UpgradeFingerprint") or "{}").get("lvl", 0)
        except ValueError: continue
        if lvl == i["maxRank"]:
            if x.get("ItemId", {}).get("$oid") in eq: used[(i["slug"], lvl)] = used.get((i["slug"], lvl), 0) + 1   # slotted: not for sale
            else: agg[(i["slug"], lvl)] = agg.get((i["slug"], lvl), 0) + 1
    for (slug, rank), n in agg.items():
        tags = next(i for i in items if i["slug"] == slug).get("tags", [])
        cat = "arcanes" if "arcane_enhancement" in tags or slug.startswith(("arcane_", "virtuos_")) else "mods"
        out.append(dict(cat=cat, slug=slug, count=n, built=None, rank=rank, subtype=None, in_use=used.get((slug, rank), 0)))
    vault = {i["slug"]: bool(i.get("vaulted")) for i in items}
    for h in out:
        h["vaulted"] = h.get("vaulted") or vault.get(h["slug"], False); h.setdefault("set_complete", False)
    return out
