"""Cross-platform OS shims for Windows, macOS, and Linux."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path


def platform_name() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def open_target(target: str) -> bool:
    """Open a URL or local file/folder cross-platform."""
    t = (target or "").strip()
    if not t:
        return False
    if t.startswith(("http://", "https://")):
        return bool(webbrowser.open(t))
    p = Path(t).expanduser()
    if sys.platform.startswith("win"):
        os.startfile(str(p))  # type: ignore[attr-defined]
        return True
    if sys.platform == "darwin":
        return subprocess.run(["open", str(p)], check=False).returncode == 0
    return subprocess.run(["xdg-open", str(p)], check=False).returncode == 0


def clipboard_get() -> str:
    if sys.platform.startswith("win"):
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Get-Clipboard"],
            capture_output=True, text=True, check=False,
        )
        return out.stdout.strip()
    if sys.platform == "darwin":
        return subprocess.run(["pbpaste"], capture_output=True, text=True, check=False).stdout
    for cmd in (["xclip", "-o", "-selection", "clipboard"], ["xsel", "-ob"], ["wl-paste"]):
        if shutil.which(cmd[0]):
            return subprocess.run(cmd, capture_output=True, text=True, check=False).stdout
    return ""


def clipboard_set(text: str) -> bool:
    if sys.platform.startswith("win"):
        p = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "$input | Set-Clipboard"],
            input=text, text=True, check=False,
        )
        return p.returncode == 0
    if sys.platform == "darwin":
        return subprocess.run(["pbcopy"], input=text, text=True, check=False).returncode == 0
    for cmd in (["xclip", "-i", "-selection", "clipboard"], ["xsel", "-ib"], ["wl-copy"]):
        if shutil.which(cmd[0]):
            return subprocess.run(cmd, input=text, text=True, check=False).returncode == 0
    return False


def set_window_capture_excluded(win_id: int, excluded: bool) -> bool:
    """Hide or show a native window to screen recorders/screenshots (WDA_EXCLUDEFROMCAPTURE on Windows)."""
    if not win_id:
        return False
    if sys.platform.startswith("win"):
        import ctypes
        from ctypes import wintypes
        WDA_NONE = 0x00000000
        WDA_EXCLUDEFROMCAPTURE = 0x00000011
        try:
            set_affinity = ctypes.windll.user32.SetWindowDisplayAffinity
            set_affinity.argtypes = (wintypes.HWND, wintypes.DWORD)
            set_affinity.restype = wintypes.BOOL
            res = set_affinity(int(win_id), WDA_EXCLUDEFROMCAPTURE if excluded else WDA_NONE)
            return bool(res)
        except Exception:
            return False
    if sys.platform == "darwin":
        try:
            from AppKit import NSApp, NSWindowSharingNone, NSWindowSharingReadOnly  # type: ignore
            for win in NSApp.windows():
                if win.windowNumber() == int(win_id):
                    win.setSharingType_(NSWindowSharingNone if excluded else NSWindowSharingReadOnly)
                    return True
        except Exception:
            return False
    return False
