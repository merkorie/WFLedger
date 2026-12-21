"""Which riven stats are wanted on each weapon, and whether a given riven has them.

Data: the community "Riven Rolls" sheet (by Megrim, Valkyrial, Lia, based on the original by 44Bananas), which lists for each
weapon the wanted positive stats per slot (best first, '>' = priority, '/' = equal) and the acceptable negatives (best first).
Rebuild the data file from a fresh copy of the sheet with:   python riven_wants.py path/to/sheet.xlsx      (needs openpyxl)
At run time only riven_wants.json is read.

How a riven is judged: its positives must fit into distinct slots of one of the weapon's builds, and its negative must be one of the
build's acceptable negatives (or it has none). The sheet only lists good rolls: a riven that isn't covered is "not wanted", not "worthless".
"""
import itertools, json, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
FILE = os.path.join(HERE, "riven_wants.json")          # next to the code, not in data/ (which is git-ignored)
SOURCE = "https://docs.google.com/spreadsheets/d/1OQGKpWXeoPaN0Cy7mTvVZMRcwvZXgIC3EO1AIRAkwDg"

# the sheet's abbreviations -> warframe.market stat slugs
ABBR = {
    "MS": "multishot", "DMG": "base_damage_/_melee_damage", "CC": "critical_chance", "CD": "critical_damage", "WPC": "weak_point_critical_chance",
    "WPD": "weak_point_damage", "SDMG": "status_damage", "SC": "status_chance", "SD": "status_duration", "FR": "fire_rate_/_attack_speed",
    "AS": "fire_rate_/_attack_speed", "RNG": "range", "PT": "punch_through", "RLS": "reload_speed", "HDMG": "melee_damage_on_heavy_attack",
    "WUP": "heavy_attack_wind_up_speed", "SLAM": "slam_attack_damage", "IC": "channeling_damage", "CCC": "chance_to_gain_extra_combo_count",
    "FIN": "finisher_damage", "SLIDE": "critical_chance_on_slide_attack", "TOX": "toxin_damage", "ELEC": "electric_damage", "COR": "corrosive",
    "VIR": "viral", "VIRAL": "viral", "IMP": "impact_damage", "PUNC": "puncture_damage", "SL": "slash_damage", "MC": "magazine_capacity",
    "PFS": "projectile_speed", "REC": "recoil", "Z": "zoom", "DTG": "damage_vs_grineer", "DTC": "damage_vs_corpus", "DTI": "damage_vs_infested",
    "AMMO": "ammo_maximum", "HEAT": "heat_damage", "COLD": "cold_damage", "GAS": "gas", "BLAST": "blast", "PARRY": "parry_angle",
}
ANYS = {"ANY", "NONE"}
NAME = {"multishot": "Multishot", "base_damage_/_melee_damage": "Damage", "critical_chance": "Crit Chance", "critical_damage": "Crit Damage",
        "weak_point_critical_chance": "Weak Point Crit", "weak_point_damage": "Weak Point Dmg", "status_damage": "Status Damage", "status_chance": "Status Chance",
        "status_duration": "Status Duration", "fire_rate_/_attack_speed": "Fire Rate / Attack Speed", "range": "Range", "punch_through": "Punch Through",
        "reload_speed": "Reload Speed", "melee_damage_on_heavy_attack": "Heavy Attack Dmg", "heavy_attack_wind_up_speed": "Wind Up", "slam_attack_damage": "Slam Dmg",
        "channeling_damage": "Initial Combo", "chance_to_gain_extra_combo_count": "Extra Combo Chance", "finisher_damage": "Finisher Dmg",
        "critical_chance_on_slide_attack": "Slide Crit", "toxin_damage": "Toxin", "electric_damage": "Electric", "corrosive": "Corrosive", "viral": "Viral",
        "impact_damage": "Impact", "puncture_damage": "Puncture", "slash_damage": "Slash", "magazine_capacity": "Magazine", "projectile_speed": "Flight Speed",
        "recoil": "Recoil", "zoom": "Zoom", "damage_vs_grineer": "vs Grineer", "damage_vs_corpus": "vs Corpus", "damage_vs_infested": "vs Infested",
        "ammo_maximum": "Ammo Max", "heat_damage": "Heat", "cold_damage": "Cold", "gas": "Gas", "blast": "Blast", "parry_angle": "Parry Angle",
        "ammo_efficiency": "Ammo Efficiency", "channeling_efficiency": "Heavy Efficiency"}

def norm(s): return re.sub(r"[^a-z0-9]+", " ", re.sub(r"\band\b", " ", re.sub(r"\([^)]*\)|\[|\]", "", s).lower().replace("&", " "))).strip()

def parse_cell(v):
    """'CC / COR > FR' -> [['CC', 'COR'], ['FR']]  (best tier first). Notes in (brackets) and * marks are dropped."""
    if not isinstance(v, str): return []
    v = re.sub(r"\([^)]*\)?", "", v).replace("*", "").replace("\\", "")
    tiers = [[t for t in re.split(r"[/\s,]+", part.strip()) if t] for part in v.split(">")]
    return [t for t in tiers if t]

def build(xlsx, out=FILE):
    import openpyxl
    ws = openpyxl.load_workbook(xlsx, data_only=True)["Rolls"]
    weapons = {}; cur = None; order = []
    for r in range(19, ws.max_row + 1):
        cell = lambda c: ws.cell(r, c).value
        name = cell(1)
        if isinstance(name, str) and name.startswith("["):
            nm = re.sub(r"\s*\([^)]*\)\s*$", "", name.strip()).strip("[] ")
            cur = weapons.setdefault(norm(nm), {"name": nm, "builds": [], "notes": []}); order.append(norm(nm))
        if cur is None: continue
        slots = [parse_cell(cell(c)) for c in (2, 3, 4)]
        if any(slots):
            cur["builds"].append({"pos": slots, "neg": parse_cell(cell(7)), "note": (cell(9) or "").strip() if isinstance(cell(9), str) else ""})
        elif isinstance(cell(9), str) and cell(9).strip(): cur["notes"].append(cell(9).strip())
    os.makedirs(os.path.dirname(out), exist_ok=True)
    json.dump({"source": SOURCE, "credit": "Riven Rolls sheet by Megrim, Valkyrial, Lia, based on the original by 44Bananas", "weapons": weapons}, open(out, "w", encoding="utf-8"))
    return len(weapons)

_DATA = [None]
def data():
    if _DATA[0] is None:
        try: _DATA[0] = json.load(open(FILE, encoding="utf-8"))["weapons"]
        except (OSError, ValueError, KeyError): _DATA[0] = {}
    return _DATA[0]

def _slug(tok, wtype):
    if tok == "EFF": return "channeling_efficiency" if wtype in ("melee", "zaw") else "ammo_efficiency"          # the sheet uses EFF for both
    return ABBR.get(tok)

def _lookup(tiers, wtype):
    """{slug: tier index} for one slot or the negatives list; 'ANY' / 'NONE' kept as keys."""
    out = {}
    for i, tier in enumerate(tiers):
        for t in tier:
            if t in ANYS: out.setdefault(t, i)
            else:
                s = _slug(t, wtype)
                if s: out.setdefault(s, i)
    return out

def _eval(build, pos, neg, wtype):
    slots = [_lookup(s, wtype) for s in build["pos"]]; slots += [{} for _ in range(3 - len(slots))]
    best = None
    for perm in itertools.permutations(range(len(slots)), min(len(pos), len(slots))):
        hits = []; score = 0
        for p, si in zip(pos, perm):
            s = slots[si]; t = s.get(p, s.get("ANY"))
            hits.append(t); score += 0 if t is None else 1000 - t
        if best is None or score > best[0]: best = (score, hits)
    hits = best[1] if best else []
    n = _lookup(build["neg"], wtype)
    if neg is None: ng = {"state": "none"}
    else:
        t = n.get(neg, n.get("ANY"))
        ng = {"state": "ok", "tier": t} if t is not None else {"state": "bad"}
    return hits, ng

def judge(weapon, pos, neg, wtype=None):
    """weapon: name or market slug; pos: positive stat slugs; neg: negative stat slug or None.
    Returns None if the sheet doesn't list this weapon, else
    {verdict: 'ideal'|'good'|'bad_neg'|'partial'|'poor', stats: {slug: True/False}, neg: 'ok'|'bad'|'none', wants: text}."""
    w = data().get(norm(weapon.replace("_", " ")) if weapon else "")
    if not w or not w["builds"] or not pos: return None
    best = None
    for b in w["builds"]:
        hits, ng = _eval(b, pos, neg, wtype)
        fit = sum(h is not None for h in hits); tiers = sum(h for h in hits if h is not None)
        key = (fit, ng["state"] != "bad", -(tiers + (ng.get("tier") or 0)))
        if best is None or key > best[0]: best = (key, b, hits, ng)
    (fit, neg_ok, _), b, hits, ng = best
    allfit = fit == len(pos)
    ideal = allfit and neg_ok and all(h == 0 for h in hits) and (ng["state"] == "none" or ng.get("tier") == 0)
    verdict = ("ideal" if ideal else "good") if allfit and neg_ok else "bad_neg" if allfit else "partial" if fit >= len(pos) - 1 and fit >= 1 else "poor"
    def text(tiers): return " > ".join("/".join(NAME.get(_slug(t, wtype), t) for t in tier) for tier in tiers)
    wants = " | ".join(text(s) for s in b["pos"]) + ("  ·  negatives: " + text(b["neg"]) if b["neg"] else "")
    return {"verdict": verdict, "stats": {p: h is not None for p, h in zip(pos, hits)}, "neg": ng["state"], "wants": wants, "note": b.get("note") or "; ".join(w["notes"][:1])}

if __name__ == "__main__":
    print(build(sys.argv[1]), "weapons written to", FILE)
