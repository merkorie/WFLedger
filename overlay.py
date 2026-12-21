"""Small always-on-top, click-through panel that shows the fissure reward read. A normal window drawn by this app:
nothing is injected into Warframe. Warframe must be in Borderless or Windowed Fullscreen for it to appear on top."""
import ctypes, ctypes.wintypes, time, tkinter as tk

BG, FG, DIM, BRASS, GREEN = "#12141b", "#e8e4d8", "#8d8a80", "#c9a45c", "#7bd88f"

def _warframe_rect():
    u = ctypes.windll.user32
    h = u.FindWindowW(None, "Warframe")
    if not h: return None
    r = ctypes.wintypes.RECT()
    return (r.left, r.top, r.right, r.bottom) if u.GetWindowRect(h, ctypes.byref(r)) and r.right - r.left > 300 else None

def run(state, enabled=lambda: True, show_for=28):
    root = tk.Tk(); root.withdraw(); root.overrideredirect(True); root.attributes("-topmost", True); root.attributes("-alpha", 0.94); root.configure(bg=BG)
    frame = tk.Frame(root, bg=BG, highlightbackground=BRASS, highlightthickness=1); frame.pack()
    title = tk.Label(frame, text="", bg=BG, fg=BRASS, font=("Constantia", 15, "bold"), anchor="w", padx=14, pady=8); title.pack(fill="x")
    body = tk.Frame(frame, bg=BG); body.pack(fill="x", padx=14, pady=(0, 10))
    shown = {"id": None, "visible": False, "sig": None}

    def clickthrough():
        u = ctypes.windll.user32; root.update_idletasks()
        h = u.GetParent(root.winfo_id()) or root.winfo_id()
        ex = u.GetWindowLongW(h, -20); u.SetWindowLongW(h, -20, ex | 0x80000 | 0x20 | 0x80 | 0x8000000)   # layered, transparent to clicks, tool window, no-activate
        u.SetWindowDisplayAffinity(h, 0x11)          # leave this window out of screen captures, so the reward reader never reads our own text back (Windows 10 2004+)

    def place():
        root.update_idletasks(); w, hgt = root.winfo_reqwidth(), root.winfo_reqheight()
        r = _warframe_rect() or (0, 0, root.winfo_screenwidth(), root.winfo_screenheight())
        x, y = r[0] + (r[2] - r[0] - w) // 2, r[1] + int((r[3] - r[1]) * 0.07)
        root.geometry(f"+{x}+{y}")
        try:
            import fissure; fissure.OVERLAY["rect"] = (x - 8, y - 8, x + w + 8, y + hgt + 8)       # the reader also skips any text inside this box, for Windows versions without the capture exclusion
        except Exception: pass

    def draw(s):
        sig = (s["state"], s["t"], len(s["items"]), s["msg"])
        if sig == shown["sig"]: return
        shown["sig"] = sig
        for c in body.winfo_children(): c.destroy()
        rows = s["items"]; best = s["best"]
        if s["state"] == "reading" and not rows: title.config(text="Reading the reward screen…")
        else:
            bt = rows[best] if best is not None else None
            title.config(text=(f"Best pick: {bt['name']}  ~{bt['plat']}p" if bt and bt.get("plat") is not None else "Fissure rewards"))
        for i, r in enumerate(rows):
            top = i == best
            row = tk.Frame(body, bg=BG); row.pack(fill="x", pady=1)
            tk.Label(row, text=("★ " if top else "   ") + r["name"], bg=BG, fg=BRASS if top else FG, font=("Bahnschrift", 13, "bold" if top else "normal"), anchor="w", width=34).pack(side="left")
            tk.Label(row, text=(f"{r['plat']}p" if r.get("plat") is not None else ("…" if r.get("loading") else (r.get("note") or "no sellers"))), bg=BG, fg=GREEN if top else FG, font=("Bahnschrift", 13, "bold"), width=11, anchor="e").pack(side="left")
            tk.Label(row, text=(f"{r['ducats']} ducats" if r.get("ducats") else ""), bg=BG, fg=DIM, font=("Bahnschrift", 11), width=11, anchor="e").pack(side="left")
            tk.Label(row, text="yours" if r.get("mine") else "", bg=BG, fg=DIM, font=("Bahnschrift", 11), width=6, anchor="e").pack(side="left")
        if s["msg"]: tk.Label(body, text=s["msg"], bg=BG, fg="#e08a6a", font=("Bahnschrift", 11), wraplength=520, justify="left").pack(anchor="w", pady=(4, 0))
        place()

    def tick():
        try:
            s = dict(state); on = enabled()
            want = on and ((s["state"] == "reading" and time.time() - s["t"] < 60) or (s["state"] == "ready" and time.time() - s["t"] < show_for) or (s["state"] == "closed" and time.time() - s["t"] < 2 and s["items"]))
            if want:
                draw(s)
                if not shown["visible"]: root.deiconify(); clickthrough(); place(); shown["visible"] = True
            elif shown["visible"]:
                root.withdraw(); shown["visible"] = False; shown["sig"] = None
                try:
                    import fissure; fissure.OVERLAY["rect"] = None
                except Exception: pass
        except Exception: pass
        root.after(120, tick)
    tick(); root.mainloop()
