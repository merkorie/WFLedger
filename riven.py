"""Riven tools: your rivens from the inventory file, similar rivens on warframe.market, a finder, and a sniper.

Everything comes from public warframe.market data and the inventory file Kronos/Tenno Ledger already syncs.
Nothing is read from the game's screen or memory.

Roll quality: the game stores each stat as a whole number from 0 to 2^30-1 that places the roll inside its allowed range,
so Value / (2^30-1) is how high in the range the roll sits (0% = worst possible, 100% = best). Absolute stat values aren't
computed (they also depend on weapon disposition), which is why quality is shown instead."""
import json, os, subprocess, time

import wfm, riven_wants

HERE = os.path.dirname(os.path.abspath(__file__))
META_FILE = os.path.join(HERE, "data", "riven_meta.json")
WATCH_FILE = os.path.join(HERE, "data", "riven_watches.json")
MAXV = 0x3FFFFFFF
ALIAS = {"WeaponMeleeDamageMod": "WeaponDamageAmountMod"}   # melee riven damage uses a different tag in the inventory file
POL = {"AP_ATTACK": "madurai", "AP_DEFENSE": "vazarin", "AP_TACTIC": "naramon", "AP_WARD": "vazarin", "AP_POWER": "zenurik", "AP_PRECEPT": "penjaga", "AP_UMBRA": "umbra"}


# ---------- real stat values (Warframe wiki "Riven Mods": v = base * (rank+1)/9 * 1.2 * L * (0.9 + 0.2u), u = roll 0..1) ----------
# base value at rank 8 per weapon class: rifle, shotgun, pistol/kitgun, archgun, melee/zaw. None = not available for that class.
_R, _S, _P, _A, _M = range(5)
BASE = {
 "critical_chance": (149.994, 90, 149.994, 99.9, 180), "critical_damage": (119.997, 90, 90, 80.1, 90), "multishot": (90, 119.7, 119.7, 60.3, None),
 "base_damage_/_melee_damage": (164.9997, 164.7, 219.6, 99.9, 164.7), "status_chance": (90, 90, 90, 60.3, 90), "status_duration": (99.99, 99.99, 99.99, 99.99, 99.99),
 "fire_rate_/_attack_speed": (60.03, 90, 74.7, 60.03, 54.9), "reload_speed": (49.995, 49.995, 49.995, 99.9, None), "magazine_capacity": (49.995, 49.995, 49.995, 60.3, None),
 "ammo_maximum": (49.95, 90, 90, 99.9, None), "impact_damage": (180,) * 5, "puncture_damage": (180,) * 5, "slash_damage": (180,) * 5,
 "cold_damage": (90, 90, 90, 119.7, 90), "heat_damage": (90, 90, 90, 119.7, 90), "toxin_damage": (90, 90, 90, 119.7, 90), "electric_damage": (90, 90, 90, 119.7, 90),
 "damage_vs_corpus": (0.45,) * 5, "damage_vs_grineer": (0.45,) * 5, "damage_vs_infested": (0.45,) * 5,
 "punch_through": (2.7, 2.7, 2.7, 2.7, None), "recoil": (90, 90, 90, 90, None), "zoom": (59.994, 41.994, 80.1, 59.994, None), "projectile_speed": (90, 90, 90, None, None),
 "chance_to_gain_extra_combo_count": (None, None, None, None, 58.77), "chance_to_gain_combo_count": (None, None, None, None, 104.85), "combo_duration": (None, None, None, None, 8.1),
 "critical_chance_on_slide_attack": (None, None, None, None, 120.006), "finisher_damage": (None, None, None, None, 119.7), "channeling_efficiency": (None, None, None, None, 73.44),
 "channeling_damage": (None, None, None, None, 24.5016), "range": (None, None, None, None, 1.9422),
}
CLASS = {"rifle": _R, "shotgun": _S, "pistol": _P, "kitgun": _P, "archgun": _A, "melee": _M, "zaw": _M}
NEGATIVE_DIRECTION = {"recoil", "ammo_efficiency", "chance_to_gain_combo_count"}      # a bonus lowers these, so they show with a minus sign
UNIT = {"punch_through": " m", "range": " m", "combo_duration": " s", "channeling_damage": ""}
LMUL = {(2, 0): (0.99, None), (2, 1): (1.2375, 0.495), (3, 0): (0.75, None), (3, 1): (0.9375, 0.75)}
D = 1.2

def stat_range(slug, wtype, rank, npos, has_curse, curse=False):
    """(min, max) magnitude of a stat at this rank for this stat count, or None if the table has no value."""
    row = BASE.get(slug); c = CLASS.get(wtype)
    if row is None or c is None or row[c] is None or (npos, int(has_curse)) not in LMUL: return None
    L = LMUL[(npos, int(has_curse))][1 if curse else 0]
    if L is None: return None
    top = row[c] * (rank + 1) / 9 * D * L
    return top * 0.9, top * 1.1

def stat_value(slug, wtype, rank, npos, has_curse, u, curse=False):
    r = stat_range(slug, wtype, rank, npos, has_curse, curse)
    return None if r is None else r[0] + (r[1] - r[0]) * u

def show(slug, mag, curse=False):
    """Text like +180.2% / -62.1% / x1.4 for a magnitude."""
    if slug.startswith("damage_vs_"): return f"x{1 + mag * (-1 if curse else 1):.2f}"
    sign = (-1 if curse else 1) * (-1 if slug in NEGATIVE_DIRECTION else 1)
    unit = UNIT.get(slug, "%")
    return f"{'+' if sign > 0 else '-'}{mag:.1f}{unit}"

def letter(q):
    """Letter for a roll quality in percent. My own scale: Altair's thresholds weren't readable."""
    return "S" if q >= 95 else "A" if q >= 80 else "B" if q >= 60 else "C" if q >= 40 else "D" if q >= 20 else "F"

def _mag(t):
    """Magnitude of a listing's stat in the table's units (faction damage is listed as a multiplier like 1.05)."""
    v = abs(t["value"])
    return abs(v - 1) if t["slug"].startswith("damage_vs_") else v

def _grade_at(stats, wtype, rank):
    pos = [t for t in stats if not t["neg"]]; has_neg = any(t["neg"] for t in stats); out = []
    for t in stats:
        rg = stat_range(t["slug"], wtype, rank, len(pos), has_neg, t["neg"]); q = None
        if rg:
            tol = 0.006 if t["slug"].startswith("damage_vs_") else 0.06      # listings round values to 1 decimal (2 for faction multipliers)
            m_ = _mag(t)
            if rg[0] - tol <= m_ <= rg[1] + tol: q = round(100 * min(max((m_ - rg[0]) / (rg[1] - rg[0]), 0), 1))
        r = lambda x: round(x, 3 if x < 10 else 1)
        out.append({**t, "q": q, "range": [r(rg[0]), r(rg[1])] if rg else None})
    return out

def grade_listing(a, wtype):
    """Grade a market listing from its displayed values. Some sellers enter the wrong rank, so other ranks are tried when the listed one doesn't fit."""
    best = None
    for rank in dict.fromkeys([a.get("rank", 0) or 0, *range(8, -1, -1)]):
        out = _grade_at(a["stats"], wtype, rank); fit = sum(t["q"] is not None for t in out)
        if best is None or fit > best[0]: best = (fit, out, rank)
    fit, out, rank = best
    for t in out: t["shown"] = show(t["slug"], _mag(t), t["neg"]) if t["slug"] in BASE or t["slug"] in NEGATIVE_DIRECTION else None
    qs = [t["q"] for t in out if not t["neg"] and t["q"] is not None]
    a["grade"] = {"quality": round(sum(qs) / len(qs)) if qs else None, "letter": letter(sum(qs) / len(qs)) if qs else None, "rank_used": rank}
    a["stats"] = out
    pos = [t["slug"] for t in out if not t["neg"]]; neg = next((t["slug"] for t in out if t["neg"]), None)
    a["want"] = riven_wants.judge(a.get("weapon"), pos, neg, wtype) if a.get("weapon") else None
    return a

def meta():
    """Riven weapons and stats (names, in-game ids, disposition). Cached for a week."""
    try:
        m = json.load(open(META_FILE, encoding="utf-8"))
        if time.time() - m["t"] < 7 * 86400: return m
    except (OSError, ValueError, KeyError): pass
    w = wfm.call("GET", "/riven/weapons")["data"]; a = wfm.call("GET", "/riven/attributes")["data"]
    m = {"t": time.time(),
         "weapons": [{"slug": x["slug"], "name": x["i18n"]["en"]["name"], "ref": x.get("gameRef"), "type": x.get("rivenType"), "disp": x.get("disposition")} for x in w],
         "attrs": [{"slug": x["slug"], "name": x["i18n"]["en"]["name"], "ref": x.get("gameRef"), "positive_only": bool(x.get("positiveOnly")), "unit": x.get("unit")} for x in a]}
    os.makedirs(os.path.dirname(META_FILE), exist_ok=True); json.dump(m, open(META_FILE, "w", encoding="utf-8"))
    return m

def _prettify(path):
    import re
    s = path.rstrip("/").split("/")[-1]
    for cut in ("Weapon", "Wep"):
        if s.endswith(cut) and len(s) > len(cut): s = s[:-len(cut)]
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s)

def my_rivens(inv_upgrades, m):
    """Rivens in the inventory file: weapon, stats with roll quality, rank, rerolls."""
    by_ref = {w["ref"]: w for w in m["weapons"] if w["ref"]}; at = {a["ref"]: a for a in m["attrs"]}
    out = []
    for u in inv_upgrades:
        if "/Randomized/" not in u.get("ItemType", ""): continue
        try: fp = json.loads(u.get("UpgradeFingerprint") or "{}")
        except ValueError: fp = {}
        oid = (u.get("ItemId") or {}).get("$oid", "")
        if "buffs" not in fp:
            out.append({"id": oid, "unrevealed": True, "weapon": None, "weapon_slug": None, "pos": [], "neg": [], "quality": None}); continue
        w = by_ref.get(fp.get("compat"))
        def stat(b, neg):
            a = at.get(ALIAS.get(b["Tag"], b["Tag"])) or {"slug": b["Tag"], "name": b["Tag"]}
            return {"slug": a["slug"], "name": a["name"], "q": round(100 * min(max(b["Value"] / MAXV, 0), 1)), "neg": neg}
        pos = [stat(b, False) for b in fp.get("buffs", [])]; neg = [stat(b, True) for b in fp.get("curses", [])]
        wt = w["type"] if w else None; rk = fp.get("lvl", 0)
        for st_, b in zip(pos + neg, fp.get("buffs", []) + fp.get("curses", [])):
            u = min(max(b["Value"] / MAXV, 0), 1); mag = stat_value(st_["slug"], wt, rk, len(pos), bool(neg), u, st_["neg"])
            rg = stat_range(st_["slug"], wt, rk, len(pos), bool(neg), st_["neg"])
            st_["shown"] = show(st_["slug"], mag, st_["neg"]) if mag is not None else None
            st_["range"] = [round(rg[0], 1), round(rg[1], 1)] if rg else None
            st_["letter"] = letter(st_["q"]) if not st_["neg"] else None
        want = riven_wants.judge(w["slug"], [s["slug"] for s in pos], neg[0]["slug"] if neg else None, wt) if w else None
        out.append({"id": oid, "unrevealed": False, "want": want, "weapon": w["name"] if w else _prettify(fp.get("compat", "")), "weapon_slug": w["slug"] if w else None,
                    "disp": w["disp"] if w else None, "pos": pos, "neg": neg, "rank": fp.get("lvl", 0), "rerolls": fp.get("rerolls", 0),
                    "polarity": POL.get(fp.get("pol"), (fp.get("pol") or "").replace("AP_", "").lower()),
                    "quality": round(sum(s["q"] for s in pos) / len(pos)) if pos else None,
                    "letter": letter(sum(s["q"] for s in pos) / len(pos)) if pos else None})
    return out

def auctions(weapon, pos=(), neg=None, no_neg=False, max_price=None, sort="price_asc"):
    """Direct-sale rivens for one weapon (public warframe.market v1 search; v2 has no auctions). Cheapest first."""
    q = f"type=riven&weapon_url_name={weapon}&buyout_policy=direct&sort_by={sort}"
    if pos: q += "&positive_stats=" + ",".join(pos)
    if neg: q += "&negative_stats=" + neg
    elif no_neg: q += "&negative_stats=none"
    for attempt in range(4):
        wait = 1.0 - (time.time() - wfm._last[0])          # this endpoint rate-limits sooner than the others (Cloudflare error 1015)
        if wait > 0: time.sleep(wait)
        wfm._last[0] = time.time()
        p = subprocess.run(["curl.exe", "-sS", "--max-time", "20", "-H", "Platform: pc", "-H", "Language: en", "-H", "Crossplay: true",
                            "https://api.warframe.market/v1/auctions/search?" + q], capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=0x08000000)
        try: rows = json.loads(p.stdout)["payload"]["auctions"]; break
        except (ValueError, KeyError):
            if attempt == 3: raise RuntimeError(f"market returned no data: {(p.stdout or p.stderr)[:80]!r}")
            time.sleep(5 * (attempt + 1))
    out = []
    for a in rows:
        it, o = a["item"], a["owner"]; price = a.get("buyout_price")
        if price is None or a.get("closed") or not a.get("visible", True): continue
        if max_price and price > max_price: continue
        out.append({"id": a["id"], "price": price, "user": o["ingame_name"], "status": o.get("status"), "weapon": it.get("weapon_url_name"),
                    "name": it.get("name"), "rank": it.get("mod_rank", 0), "rerolls": it.get("re_rolls", 0), "polarity": it.get("polarity"),
                    "stats": [{"slug": t["url_name"], "value": t["value"], "neg": not t["positive"]} for t in it.get("attributes", [])],
                    "created": a.get("created")})
    return out

def compare(mine, listings):
    """Where one of your rivens sits among current listings for the same weapon."""
    pos = {s["slug"] for s in mine["pos"]}; neg = {s["slug"] for s in mine["neg"]}
    def shared(a): return len(pos & {s["slug"] for s in a["stats"] if not s["neg"]})
    def aneg(a): return {s["slug"] for s in a["stats"] if s["neg"]}
    exact = [a for a in listings if {s["slug"] for s in a["stats"] if not s["neg"]} == pos and aneg(a) == neg]
    close = [a for a in listings if a not in exact and shared(a) >= min(2, len(pos)) and (not neg or aneg(a) == neg)]
    cheapest = lambda l: min((a["price"] for a in l), default=None)
    online = lambda l: [a for a in l if a["status"] in ("ingame", "online")]
    return {"listings": len(listings), "cheapest_any": cheapest(listings), "exact_n": len(exact), "exact_min": cheapest(exact), "exact_online_min": cheapest(online(exact)),
            "close_n": len(close), "close_min": cheapest(close), "close_online_min": cheapest(online(close))}

# ---------- sniper watches ----------
def load_watches():
    try: return json.load(open(WATCH_FILE, encoding="utf-8"))
    except (OSError, ValueError): return []

def save_watches(w):
    os.makedirs(os.path.dirname(WATCH_FILE), exist_ok=True); json.dump(w, open(WATCH_FILE, "w", encoding="utf-8"))

def whisper(a, weapon_name):
    return f'/w {a["user"]} Hi! I want to buy your {weapon_name} Riven ({a["name"]}) for {a["price"]} platinum. (warframe.market)'
