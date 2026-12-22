"""Customizable global & in-app keyboard shortcuts for BuddyAI."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from config import DATA_DIR

SHORTCUTS_PATH = DATA_DIR / "shortcuts.json"

DEFAULT_SHORTCUTS: dict[str, dict[str, Any]] = {
    "toggle_panel": {"id": 1, "label": "Show / Hide HUD Panel", "combo": "Ctrl+Alt+J"},
    "toggle_mic": {"id": 2, "label": "Mute / Unmute Microphone", "combo": "Ctrl+Alt+M"},
    "push_to_talk": {"id": 3, "label": "Push to Talk", "combo": "Ctrl+Alt+Space"},
    "stop_all": {"id": 4, "label": "Stop Speaking / Cancel Tasks", "combo": "Ctrl+Alt+X"},
    "toggle_stealth": {"id": 5, "label": "Hide from Screen Recorders", "combo": "Ctrl+Alt+H"},
    "quick_ask": {"id": 6, "label": "Open Command Palette / Quick Ask", "combo": "Ctrl+Alt+K"},
}

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

_SPECIAL_VK = {
    "SPACE": 0x20,
    "ENTER": 0x0D,
    "RETURN": 0x0D,
    "TAB": 0x09,
    "ESC": 0x1B,
    "ESCAPE": 0x1B,
    "BACKSPACE": 0x08,
    "DELETE": 0x2E,
    "DEL": 0x2E,
    "UP": 0x26,
    "DOWN": 0x28,
    "LEFT": 0x25,
    "RIGHT": 0x27,
    **{f"F{i}": 0x6F + i for i in range(1, 13)},
}

_lock = threading.Lock()


def parse_hotkey(combo: str) -> tuple[int, int]:
    """Parse 'Ctrl+Alt+H' into (win32_modifiers, virtual_key_code). Raises ValueError if invalid."""
    parts = [p.strip() for p in (combo or "").split("+") if p.strip()]
    if not parts:
        raise ValueError("Empty shortcut")
    mods = 0
    key_part = parts[-1].upper()
    for mod in parts[:-1]:
        m = mod.upper()
        if m in ("CTRL", "CONTROL"):
            mods |= MOD_CONTROL
        elif m == "ALT":
            mods |= MOD_ALT
        elif m == "SHIFT":
            mods |= MOD_SHIFT
        elif m in ("WIN", "SUPER", "META", "CMD"):
            mods |= MOD_WIN
        else:
            raise ValueError(f"Unknown modifier: {mod}")
    if key_part in _SPECIAL_VK:
        vk = _SPECIAL_VK[key_part]
    elif len(key_part) == 1 and key_part.isascii() and key_part.isalnum():
        vk = ord(key_part)
    else:
        raise ValueError(f"Unsupported key: {parts[-1]}")
    if mods == 0 and key_part not in {f"F{i}" for i in range(1, 13)}:
        raise ValueError("Global shortcuts require at least one modifier (Ctrl, Alt, Shift, Win) or an F-key")
    return mods | MOD_NOREPEAT, vk


def load_shortcuts() -> dict[str, dict[str, Any]]:
    with _lock:
        merged = {k: dict(v) for k, v in DEFAULT_SHORTCUTS.items()}
        if SHORTCUTS_PATH.is_file():
            try:
                saved = json.loads(SHORTCUTS_PATH.read_text(encoding="utf-8"))
                for k, v in saved.items():
                    if k in merged and isinstance(v, dict) and v.get("combo"):
                        merged[k]["combo"] = str(v["combo"])
            except Exception:
                pass
        return merged


def save_shortcuts(shortcuts: dict[str, dict[str, Any]]) -> None:
    with _lock:
        SHORTCUTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        SHORTCUTS_PATH.write_text(json.dumps(shortcuts, indent=2), encoding="utf-8")


def set_shortcuts(changes: dict[str, str]) -> dict[str, dict[str, Any]]:
    all_shortcuts = load_shortcuts()
    for action, combo in changes.items():
        if action not in DEFAULT_SHORTCUTS:
            raise ValueError(f"Unknown shortcut action: {action}")
        all_shortcuts[action]["combo"] = combo.strip()
    occupied = {}
    for info in all_shortcuts.values():
        parsed = parse_hotkey(info["combo"])
        if parsed in occupied:
            raise ValueError(f"{info['combo']} is already assigned to {occupied[parsed]}.")
        occupied[parsed] = info["label"]
    save_shortcuts(all_shortcuts)
    return all_shortcuts


def set_shortcut(action: str, combo: str) -> dict[str, Any]:
    return set_shortcuts({action: combo})[action]


def reset_defaults() -> dict[str, dict[str, Any]]:
    defaults = {k: dict(v) for k, v in DEFAULT_SHORTCUTS.items()}
    save_shortcuts(defaults)
    return defaults
