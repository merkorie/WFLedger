#Requires AutoHotkey v2.0
; Warframe: orbiter -> navigation -> clan dojo, one hotkey. Edit the STEPS below to match your UI.
;
;   F7        run the sequence
;   F12       ABORT immediately (also stops any held key)
;   Ctrl+F7   calibrate: hover a button, press it, and it copies "x, y" as window ratios to the clipboard
;
; Click positions are stored as ratios of the Warframe window (0.0-1.0) so they survive resolution changes.
; I could not see your menus, so every click below is a placeholder you must calibrate before use.

WIN := "ahk_exe Warframe.x64.exe"

; type: key = tap | hold = hold key for ms | click = click at ratio x,y | wait = ms pause
STEPS := [
    {t: "key",   v: "Escape"},                    ; open the pause menu
    {t: "wait",  ms: 800},
    {t: "click", x: 0.50, y: 0.40},               ; PLACEHOLDER: "Return to Orbiter" (calibrate!)
    {t: "wait",  ms: 12000},                      ; orbiter load time - raise if you load slower
    {t: "hold",  v: "q", ms: 700},                ; hold Q (your Navigation shortcut)
    {t: "wait",  ms: 1500},
    {t: "click", x: 0.50, y: 0.30},               ; PLACEHOLDER: Navigation / Relays & Dojo tab
    {t: "wait",  ms: 800},
    {t: "click", x: 0.50, y: 0.50},               ; PLACEHOLDER: Clan Dojo
    {t: "wait",  ms: 800},
    {t: "click", x: 0.50, y: 0.70},               ; PLACEHOLDER: Travel / Confirm
    {t: "wait",  ms: 15000}                       ; dojo load time
    ; Dojo layouts differ, so walking to the trading post is NOT automated here.
]

aborted := false

F12:: {
    global aborted := true
    for k in ["w", "a", "s", "d", "q", "Shift"]
        Send("{" k " up}")
    ToolTip("aborted")
    SetTimer(() => ToolTip(), -1500)
}

F7:: {
    global aborted := false
    if !WinActive(WIN) {
        MsgBox("Warframe isn't the focused window.")
        return
    }
    WinGetPos(&wx, &wy, &ww, &wh, WIN)
    for s in STEPS {
        if aborted || !WinActive(WIN)      ; stop if you alt-tab away or hit F12
            return
        switch s.t {
            case "key":   Send("{" s.v "}")
            case "hold":  Send("{" s.v " down}"), Sleep(s.ms), Send("{" s.v " up}")
            case "click": MouseMove(wx + s.x * ww, wy + s.y * wh, 10), Sleep(150), Click()
            case "wait":
                t := A_TickCount + s.ms
                while A_TickCount < t && !aborted
                    Sleep(50)
        }
    }
    ToolTip("done")
    SetTimer(() => ToolTip(), -1500)
}

^F7:: {
    if !WinExist(WIN) {
        MsgBox("Warframe window not found.")
        return
    }
    WinGetPos(&wx, &wy, &ww, &wh, WIN)
    MouseGetPos(&mx, &my)
    r := Format("x: {:.2f}, y: {:.2f}", (mx - wx) / ww, (my - wy) / wh)
    A_Clipboard := r
    ToolTip("copied " r)
    SetTimer(() => ToolTip(), -2000)
}
