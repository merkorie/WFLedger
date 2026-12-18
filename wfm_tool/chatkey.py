"""One hotkey press = one chat line. Reads queue.txt, types the next line into Warframe's chat.

F8  send next line      F9  skip a line      Ctrl+F8  quit
Only fires while the Warframe window is focused. Never presses anything on its own.
Use --dry to just print what each press would send.
"""
import ctypes, ctypes.wintypes as W, sys, time, os

QUEUE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "queue.txt")
CHAT_KEY = 0x54          # 'T' opens chat by default; change if you rebound it
VK_RETURN = 0x0D
u32 = ctypes.windll.user32
KEYUP, UNICODE = 0x0002, 0x0004

class KI(ctypes.Structure):
    _fields_ = [("wVk", W.WORD), ("wScan", W.WORD), ("dwFlags", W.DWORD), ("time", W.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]
class INP(ctypes.Structure):
    class _U(ctypes.Union): _fields_ = [("ki", KI)]
    _anonymous_ = ("u",); _fields_ = [("type", W.DWORD), ("u", _U)]

def _send(vk=0, scan=0, flags=0):
    i = INP(type=1, ki=KI(vk, scan, flags, 0, None)); u32.SendInput(1, ctypes.byref(i), ctypes.sizeof(i))

def tap(vk): _send(vk); time.sleep(0.03); _send(vk, flags=KEYUP)

def type_text(s):
    for ch in s:
        _send(0, ord(ch), UNICODE); time.sleep(0.02); _send(0, ord(ch), UNICODE | KEYUP)

def foreground_title():
    h = u32.GetForegroundWindow(); n = u32.GetWindowTextLengthW(h)
    b = ctypes.create_unicode_buffer(n + 1); u32.GetWindowTextW(h, b, n + 1); return b.value

def main():
    dry = "--dry" in sys.argv
    lines = [l.strip() for l in open(QUEUE, encoding="utf-8") if l.strip()] if os.path.exists(QUEUE) else []
    if not lines: sys.exit("queue.txt is empty - run: python wfm.py buyers --queue inv")
    for i, (mod, vk) in enumerate([(0, 0x77), (0, 0x78), (0x2, 0x77)], 1):   # F8, F9, Ctrl+F8
        if not u32.RegisterHotKey(None, i, mod, vk): sys.exit("hotkey already in use")
    print(f"{len(lines)} queued. F8 send | F9 skip | Ctrl+F8 quit" + (" [dry run]" if dry else ""))
    msg = W.MSG(); pos = 0
    while pos < len(lines) and u32.GetMessageW(ctypes.byref(msg), None, 0, 0):
        if msg.message != 0x0312: continue
        hk = msg.wParam
        if hk == 3: break
        if hk == 2: print("skipped:", lines[pos]); pos += 1; continue
        if not dry and "warframe" not in foreground_title().lower():
            print("Warframe isn't the focused window - not sending."); continue
        print("sending:", lines[pos])
        if not dry:
            tap(CHAT_KEY); time.sleep(0.25); type_text(lines[pos]); time.sleep(0.1); tap(VK_RETURN)
        pos += 1
    print("done")

if __name__ == "__main__": main()
