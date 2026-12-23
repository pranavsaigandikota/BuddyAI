"""Instant commands: obvious requests run in ~0.1 s with no model call.

try_run(text) returns the reply to show/speak, or None when the request needs the model.
"""
from __future__ import annotations

import ctypes
import datetime as dt
import difflib
import json
import os
import re
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

import net_policy

WIN = sys.platform == "win32"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_FILLER = re.compile(
    r"^(?:(?:hey|hi|ok|okay|yo)\s+)?(?:buddy|jarvis)?[\s,]*(?:please\s+|can you\s+|could you\s+|would you\s+)?", re.I)
_TRAIL = re.compile(r"[\s,]*(?:please|for me|now|thanks|thank you)?[\s.!?]*$", re.I)

SITES = {
    "youtube": "https://www.youtube.com", "gmail": "https://mail.google.com", "google": "https://www.google.com",
    "google calendar": "https://calendar.google.com", "calendar": "https://calendar.google.com",
    "google drive": "https://drive.google.com", "drive": "https://drive.google.com",
    "google maps": "https://www.google.com/maps", "maps": "https://www.google.com/maps",
    "netflix": "https://www.netflix.com", "twitch": "https://www.twitch.tv", "reddit": "https://www.reddit.com",
    "chatgpt": "https://chatgpt.com", "github": "https://github.com", "x": "https://x.com", "twitter": "https://x.com",
    "amazon": "https://www.amazon.com", "facebook": "https://www.facebook.com", "instagram": "https://www.instagram.com",
    "whatsapp web": "https://web.whatsapp.com", "outlook": "https://outlook.live.com",
}
BUILTIN_APPS = {
    "notepad": "notepad.exe", "calculator": "calc.exe", "calc": "calc.exe", "paint": "mspaint.exe",
    "file explorer": "explorer.exe", "explorer": "explorer.exe", "files": "explorer.exe",
    "task manager": "taskmgr.exe", "settings": "ms-settings:", "control panel": "control.exe",
    "command prompt": "cmd.exe", "cmd": "cmd.exe", "terminal": "wt.exe", "powershell": "powershell.exe",
    "snipping tool": "ms-screenclip:", "camera": "microsoft.windows.camera:", "clock": "ms-clock:",
}

VK = {"vol_up": 0xAF, "vol_down": 0xAE, "mute": 0xAD, "next": 0xB0, "prev": 0xB1, "play_pause": 0xB3}


def _press(key: str, times: int = 1) -> None:
    for _ in range(times):
        ctypes.windll.user32.keybd_event(VK[key], 0, 0, 0)
        ctypes.windll.user32.keybd_event(VK[key], 0, 2, 0)


def _ps(command: str) -> str:
    r = subprocess.run(["powershell", "-NoProfile", "-Command", command], capture_output=True, text=True,
                       timeout=10, creationflags=_NO_WINDOW)
    return (r.stdout or "").strip() if r.returncode == 0 else ""


# ---------------------------------------------------------------- app index
_index: dict[str, str] = {}
_index_lock = threading.Lock()
_index_ready = threading.Event()


def _build_index() -> None:
    found: dict[str, str] = {}
    roots = [Path(os.environ.get("ProgramData", r"C:\ProgramData")) / r"Microsoft\Windows\Start Menu\Programs",
             Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs"]
    for root in roots:
        if root.is_dir():
            for lnk in root.rglob("*.lnk"):
                name = lnk.stem.lower()
                if "uninstall" not in name and "readme" not in name:
                    found.setdefault(name, str(lnk))
    try:
        apps = json.loads(_ps("Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress") or "[]")
        for a in apps if isinstance(apps, list) else [apps]:
            name = (a.get("Name") or "").lower()
            if name and "uninstall" not in name:
                found.setdefault(name, f"shell:AppsFolder\\{a.get('AppID')}")
    except (ValueError, subprocess.TimeoutExpired, OSError):
        pass
    with _index_lock:
        _index.clear()
        _index.update(found)
    _index_ready.set()


def warm() -> None:
    """Build the app index in the background so the first "open X" is instant."""
    if WIN and not _index_ready.is_set():
        threading.Thread(target=_build_index, name="app-index", daemon=True).start()


def _find_app(name: str) -> str:
    if not _index_ready.wait(timeout=8):
        return ""
    with _index_lock:
        names = list(_index)
        if name in _index:
            return _index[name]
        starts = sorted((n for n in names if n.startswith(name)), key=len)
        if starts:
            return _index[starts[0]]
        word = re.compile(rf"\b{re.escape(name)}\b")
        within = sorted((n for n in names if word.search(n)), key=len)
        if within:
            return _index[within[0]]
        close = difflib.get_close_matches(name, names, n=1, cutoff=0.82)
        return _index[close[0]] if close else ""


def _open(target: str) -> str:
    t = target.strip().lower()
    t = re.sub(r"^(?:the|my)\s+", "", t)
    t = re.sub(r"\s+(?:app|application|program|website|site)$", "", t)
    if not t or len(t.split()) > 4 or re.search(r"[\\/:]|\b(?:and|then|with|file|folder|document)\b", t):
        return ""
    if t in SITES:
        if net_policy.offline():
            return net_policy.refuse("opening a web page", SITES[t])
        webbrowser.open(SITES[t])
        return f"Opening {target.strip()}."
    builtin = BUILTIN_APPS.get(t)
    if builtin:
        os.startfile(builtin) if ":" in builtin else subprocess.Popen(builtin, creationflags=_NO_WINDOW)
        return f"Opening {target.strip()}."
    found = _find_app(t)
    if not found:
        return ""
    if found.startswith("shell:"):
        subprocess.Popen(["explorer.exe", found], creationflags=_NO_WINDOW)
    else:
        os.startfile(found)
    return f"Opening {Path(found).stem if not found.startswith('shell:') else target.strip()}."


# ---------------------------------------------------------------- brightness
def _brightness(level: int | None = None, delta: int = 0) -> str:
    cur = _ps("(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness).CurrentBrightness")
    if not cur.strip().isdigit():
        return "This screen doesn't support brightness control from Windows."
    new = max(0, min(100, level if level is not None else int(cur.split()[0]) + delta))
    _ps(f"(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods)"
        f" | Invoke-CimMethod -MethodName WmiSetBrightness -Arguments @{{Brightness={new}; Timeout=0}}")
    return f"Brightness {new}%."


# ---------------------------------------------------------------- dispatch
def _normalize(text: str) -> str:
    t = _FILLER.sub("", (text or "").strip())
    return _TRAIL.sub("", t).strip().lower()


def try_run(text: str) -> str | None:
    t = _normalize(text)
    if not t or len(t) > 60:
        return None
    now = dt.datetime.now()
    if re.fullmatch(r"(?:what(?:'s| is) the )?time(?: is it)?|what time is it", t):
        return f"It's {now.strftime('%I:%M %p').lstrip('0')}."
    if re.fullmatch(r"(?:what(?:'s| is) )?(?:the |today'?s )?date(?: today)?|what day is (?:it|today)", t):
        return f"It's {now.strftime('%A, %B')} {now.day}."
    if not WIN:
        return None

    if re.fullmatch(r"(?:turn (?:the )?volume up|volume up|louder|turn it up)", t):
        _press("vol_up", 5)
        return "Volume up."
    if re.fullmatch(r"(?:turn (?:the )?volume down|volume down|quieter|turn it down)", t):
        _press("vol_down", 5)
        return "Volume down."
    if re.fullmatch(r"(?:un)?mute(?: (?:the )?(?:volume|sound|audio))?", t):
        _press("mute")
        return "Done."
    m = re.fullmatch(r"(?:set |turn )?(?:the )?volume (?:to |at )?(\d{1,3})(?: ?%| percent)?", t)
    if m:
        level = max(0, min(100, int(m.group(1))))
        _press("vol_down", 50)
        _press("vol_up", round(level / 2))
        return f"Volume {level}%."

    # Bare "stop" is left alone: it means "stop talking" to Buddy.
    if re.fullmatch(r"(?:pause|play|resume)(?: (?:the )?(?:music|song|video|track|media|playback))?"
                    r"|stop (?:the )?(?:music|song|video|playback)", t):
        _press("play_pause")
        return "Done."
    if re.fullmatch(r"(?:next|skip)(?: (?:the |this )?(?:song|track|video))?", t):
        _press("next")
        return "Next track."
    if re.fullmatch(r"(?:previous|last) (?:song|track|video)|previous", t):
        _press("prev")
        return "Previous track."

    m = re.fullmatch(r"(?:set |turn )?(?:the )?(?:screen )?brightness (?:to |at )?(\d{1,3})(?: ?%| percent)?", t)
    if m:
        return _brightness(level=int(m.group(1)))
    if re.fullmatch(r"(?:turn )?(?:the )?(?:screen )?brightness up|brighter", t):
        return _brightness(delta=20)
    if re.fullmatch(r"(?:turn )?(?:the )?(?:screen )?brightness down|dimmer|dim (?:the )?screen", t):
        return _brightness(delta=-20)

    if re.fullmatch(r"lock (?:the |my )?(?:pc|computer|screen|laptop)", t):
        ctypes.windll.user32.LockWorkStation()
        return "Locked."

    m = re.fullmatch(r"(?:open|launch|start|run)\s+(.+)", t)
    if m:
        return _open(m.group(1)) or None
    return None
