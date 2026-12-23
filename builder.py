"""When Buddy is stuck, ask the builder in the open Grok chat and keep the question.

The lesson request is saved under data/builder_inbox. The same goal is not asked twice
in half an hour. A taught skill in data/skills is how Buddy does it alone next time.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from pathlib import Path

import net_policy
import win32clipboard
import win32con
import win32gui

log = logging.getLogger("jarvis.builder")

ROOT = Path(__file__).resolve().parent
INBOX = ROOT / "data" / "builder_inbox"
CURSOR = Path.home() / "AppData/Local/Programs/cursor/resources/app/bin/cursor.cmd"
REPEAT_S = 30 * 60


def ask_builder(goal: str, problem: str, tried: str = "", deliver: bool = True) -> bool:
    """Open this project's Grok chat and ask for a capability Buddy is missing."""
    goal = " ".join((goal or "").split()).strip()
    problem = " ".join((problem or "").split()).strip()
    tried = " ".join((tried or "").split()).strip()
    if len(goal) < 8 or not problem:
        return False
    key = goal[:180].casefold()
    INBOX.mkdir(parents=True, exist_ok=True)
    stamp = INBOX / "latest.json"
    now = time.time()
    if stamp.is_file():
        try:
            prior = json.loads(stamp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            prior = {}
        if prior.get("key") == key and now - float(prior.get("at") or 0) < REPEAT_S:
            return False
    question = (
        "Buddy is stuck and still learning. Teach it how to do this, build the missing piece in "
        f"{ROOT}, and save a skill under data/skills so it can do this next time without asking.\n\n"
        f"Goal: {goal[:900]}\n"
        f"What went wrong: {problem[:600]}\n"
        f"What it tried: {tried[:800] or 'Looked it up and ran out of progress.'}"
    )
    path = INBOX / "latest.md"
    path.write_text(question + "\n", encoding="utf-8")
    stamp.write_text(json.dumps({"key": key, "at": now, "path": str(path)}), encoding="utf-8")
    log.info("builder question saved: %s", goal[:120])
    # Pasting the task into Cursor sends it to a cloud model, so it happens only when someone asked for that.
    if deliver and os.environ.get("JARVIS_BUILDER_HANDOFF") == "1" and not net_policy.refuse("the builder hand-off"):
        try:
            _deliver(path, question)
        except Exception as error:
            log.warning("could not open the builder chat: %s", error)
    return True


def _deliver(path: Path, question: str) -> None:
    if CURSOR.is_file():
        subprocess.Popen(
            [str(CURSOR), "-r", "-g", str(path)],
            cwd=ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        time.sleep(0.8)
    hwnd = _grok_window()
    if not hwnd:
        return
    _focus(hwnd)
    import pyautogui
    pyautogui.hotkey("ctrl", "l")
    time.sleep(0.25)
    _clipboard(question)
    pyautogui.hotkey("ctrl", "v")
    time.sleep(0.15)
    pyautogui.press("enter")


def _grok_window() -> int:
    found = []

    def visit(hwnd, _):
        if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd).startswith("Grok Build"):
            found.append(hwnd)

    win32gui.EnumWindows(visit, None)
    return found[-1] if found else 0


def _focus(hwnd: int) -> None:
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        pass
    time.sleep(0.2)


def _clipboard(text: str) -> None:
    win32clipboard.OpenClipboard()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardText(text, win32con.CF_UNICODETEXT)
    finally:
        win32clipboard.CloseClipboard()
