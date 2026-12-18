"""Checklist (daily/weekly auto-reset) and notes, stored as small JSON files in data/."""
import json, os, secrets, time
from datetime import datetime, timedelta, timezone

D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
CL, NT = os.path.join(D, "checklist.json"), os.path.join(D, "notes.json")

DEFAULTS = [("daily", t) for t in (
    "Log in and claim the daily reward", "Sortie", "Spend / cap syndicate standing", "Steel Path Incursions (3)",
    "Use Focus cap", "Trade-in or sell spare items")] + [("weekly", t) for t in (
    "Archon Hunt", "Duviri Circuit rewards", "Netracells (5 missions)", "Deep Archimedea / Temporal Archimedea",
    "Teshin: Steel Path honors", "Maroo's Bazaar: Ayatan treasure hunt", "Nightwave weekly acts", "The Icebind (Yuvan Peak)", "Descendia")]

def _read(p, default):
    try: return json.load(open(p, encoding="utf-8"))
    except (OSError, ValueError): return default

def _write(p, data):
    os.makedirs(D, exist_ok=True); open(p + ".tmp", "w", encoding="utf-8").write(json.dumps(data, indent=1)); os.replace(p + ".tmp", p)

def last_reset(period, now=None):
    """Most recent reset in UTC: daily 00:00, weekly Monday 00:00."""
    n = datetime.fromtimestamp(now or time.time(), timezone.utc)
    d = n.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "weekly": d -= timedelta(days=d.weekday())
    return d.timestamp()

def next_reset(period, now=None):
    return last_reset(period, now) + (86400 if period == "daily" else 7 * 86400)

def checklist():
    items = _read(CL, None)
    if items is None:
        items = [{"id": secrets.token_hex(4), "period": p, "text": t, "done_at": 0} for p, t in DEFAULTS]; _write(CL, items)
    return {"items": [dict(i, done=i["done_at"] >= last_reset(i["period"]) if i["period"] != "once" else i["done_at"] > 0) for i in items],
            "reset": {"daily": next_reset("daily"), "weekly": next_reset("weekly")}}

def toggle(id_):
    items = _read(CL, [])
    for i in items:
        if i["id"] == id_:
            done = i["done_at"] >= last_reset(i["period"]) if i["period"] != "once" else i["done_at"] > 0
            i["done_at"] = 0 if done else time.time()
    _write(CL, items)

def add(text, period):
    items = _read(CL, []); text = (text or "").strip()[:200]
    if text and period in ("daily", "weekly", "once"):
        items.append({"id": secrets.token_hex(4), "period": period, "text": text, "done_at": 0}); _write(CL, items)

def remove(id_):
    _write(CL, [i for i in _read(CL, []) if i["id"] != id_])

def notes(): return sorted(_read(NT, []), key=lambda n: -n["updated"])

def save_note(id_, title, body):
    ns = _read(NT, []); n = next((x for x in ns if x["id"] == id_), None)
    if not n:
        n = {"id": secrets.token_hex(4)}; ns.append(n)
    n.update(title=(title or "Untitled")[:120], body=(body or "")[:200000], updated=time.time()); _write(NT, ns); return n["id"]

def delete_note(id_): _write(NT, [n for n in _read(NT, []) if n["id"] != id_])
