"""Desktop notifications (Windows toasts) for world-state events. Rules are opt-in and live in settings.json."""
import os, subprocess, time
from datetime import datetime, timezone

DEFAULTS = {"enabled": False,
            "fissure": {"on": False, "tiers": [], "types": [], "sp": "any"},   # empty lists = any
            "baro": True, "arbitration": False, "foundry": True,
            "cycles": {"cetus_night": False, "vallis_warm": False, "cambion_vome": False}}

def merged(user):
    n = {**DEFAULTS, **(user or {})}
    n["fissure"] = {**DEFAULTS["fissure"], **(n.get("fissure") or {})}
    n["cycles"] = {**DEFAULTS["cycles"], **(n.get("cycles") or {})}
    return n

def _ts(iso):
    try: return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except Exception: return 0

PS = r'''
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$x = New-Object Windows.Data.Xml.Dom.XmlDocument
$t = [System.Security.SecurityElement]::Escape($env:TL_TITLE); $m = [System.Security.SecurityElement]::Escape($env:TL_MSG)
$x.LoadXml("<toast><visual><binding template='ToastGeneric'><text>$t</text><text>$m</text></binding></visual></toast>")
$id = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($id).Show([Windows.UI.Notifications.ToastNotification]::new($x))
'''

def toast(title, msg):
    """Show a Windows toast. Text goes through environment variables, never into the script text."""
    env = dict(os.environ, TL_TITLE=title[:100], TL_MSG=msg[:250])
    p = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", PS], env=env,
                       capture_output=True, text=True, creationflags=0x08000000)
    return p.returncode == 0

def evaluate(rules, ws, foundry_items, seen, now=None):
    """Return list of (key, title, message) for events that match your rules and haven't been announced."""
    r = merged(rules); now = now or time.time(); out = []
    def add(k, t, m):
        if k not in seen: out.append((k, t, m))
    f = r["fissure"]
    if f["on"]:
        for x in ws.get("fissures", []):
            if _ts(x["expiry"]) <= now or x.get("isStorm"): continue
            if f["tiers"] and x["tier"] not in f["tiers"]: continue
            if f["types"] and x["missionType"] not in f["types"]: continue
            if f["sp"] == "only" and not x.get("isHard"): continue
            if f["sp"] == "no" and x.get("isHard"): continue
            add(f'fis|{x["node"]}|{x["missionType"]}|{x["expiry"]}', f'{x["tier"]} fissure',
                f'{x["missionType"]} – {x["node"]}' + (" (Steel Path)" if x.get("isHard") else ""))
    b = ws.get("baro") or {}
    if r["baro"] and b.get("activation") and _ts(b["activation"]) <= now < _ts(b["expiry"] or ""):
        add(f'baro|{b["activation"]}', "Baro Ki'Teer has arrived", b.get("location") or "")
    a = ws.get("arbitration")
    if r["arbitration"] and a and _ts(a["expiry"]) > now:
        add(f'arb|{a["node"]}|{a["expiry"]}', "Arbitration", f'{a["type"]} – {a["node"]} ({a["enemy"]})')
    cyc = ws.get("cycles", {})
    for flag, name, state, label in (("cetus_night", "Cetus", "night", "Cetus: night has begun"),
                                     ("vallis_warm", "Orb Vallis", "warm", "Orb Vallis: warm"),
                                     ("cambion_vome", "Cambion Drift", "vome", "Cambion Drift: Vome")):
        c = cyc.get(name)
        if r["cycles"][flag] and c and c["state"] == state and _ts(c["expiry"]) > now:
            add(f'cyc|{name}|{c["expiry"]}', label, "")
    if r["foundry"]:
        for it in foundry_items:
            if it["ready"]: add(f'foundry|{it["name"]}|{it["done_at"]}', "Foundry: ready to collect", it["name"])
    return out
