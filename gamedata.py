"""Keeps data/export fresh from the open-source warframe-public-export-plus repo (same source Cephalon Kronos uses)."""
import json, os, subprocess, time

HERE = os.path.dirname(os.path.abspath(__file__))
DIR = os.path.join(HERE, "data", "export")
BASE = "https://raw.githubusercontent.com/calamity-inc/warframe-public-export-plus/master"
FILES = ["ExportWarframes.json", "ExportWeapons.json", "ExportSentinels.json", "ExportRecipes.json",
         "ExportResources.json", "ExportRelics.json", "ExportRewards.json", "ExportArcanes.json",
         "dict.en.json"]
STAMP = os.path.join(DIR, ".updated")

def age_days():
    try: return (time.time() - os.path.getmtime(STAMP)) / 86400
    except OSError: return None

def update(out_dir=DIR):
    """Download each file to a temp name, check it parses as a JSON object, then swap it in."""
    os.makedirs(out_dir, exist_ok=True); ok, failed = [], []
    for f in FILES:
        tmp = os.path.join(out_dir, f + ".new")
        p = subprocess.run(["curl.exe", "-sSL", "--max-time", "120", "-o", tmp, "-w", "%{http_code}", f"{BASE}/{f}"],
                           capture_output=True, text=True)
        try:
            if p.stdout.strip() != "200": raise ValueError("http " + p.stdout.strip())
            d = json.load(open(tmp, encoding="utf-8"))
            if not isinstance(d, dict) or not d: raise ValueError("not a JSON object")
            os.replace(tmp, os.path.join(out_dir, f)); ok.append(f)
        except Exception as e:
            failed.append(f"{f}: {e}")
            try: os.remove(tmp)
            except OSError: pass
    if ok: open(os.path.join(out_dir, ".updated"), "w").write(str(time.time()))
    return {"ok": not failed, "updated": len(ok), "failed": failed}

if __name__ == "__main__": print(update())
