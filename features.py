"""Modular feature toggles for BuddyAI (first-time install & runtime UI).

Allows users to install and enable only the features they need (e.g. skip Study,
Coding, Voice, Browser Agents, Phone Control, or Media) to keep disk usage small.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from config import DATA_DIR

FEATURES_PATH = DATA_DIR / "features.json"

FEATURE_CATALOG: dict[str, dict[str, Any]] = {
    "voice": {
        "label": "Voice & Wake Word (Mic, Whisper STT, Piper/F5-TTS)",
        "default": True,
        "packages": [
            "faster-whisper>=1.1.1", "silero-vad>=5.1.2", "openwakeword>=0.6.0",
            "resemblyzer>=0.1.4", "setuptools>=69,<71", "onnxruntime>=1.20",
            "sounddevice>=0.5", "soundfile>=0.12", "piper-tts>=1.9",
        ],
    },
    "coding": {
        "label": "Coding & Web Builder (File/Shell tools, Anti-Slop Web & Backend)",
        "default": True,
        "packages": [],
    },
    "study": {
        "label": "Study Mode (PDF/Word document reader & study workspace)",
        "default": False,
        "packages": ["pypdf>=5.0", "python-docx>=1.1"],
    },
    "browser": {
        "label": "Browser & Desktop Agents (Playwright & UI Automation)",
        "default": False,
        "packages": ["playwright>=1.50", "pyautogui>=0.9.54", "uiautomation>=2.0.29"],
    },
    "phone": {
        "label": "Phone Control & Telegram (FastAPI, WebSocket, Tailscale)",
        "default": False,
        "packages": ["fastapi>=0.115", "uvicorn[standard]>=0.30", "python-multipart>=0.0.9"],
    },
    "media": {
        "label": "Video & Media Studio (YouTube saves, OpenCV/MediaPipe)",
        "default": False,
        "packages": ["yt-dlp>=2025.1.15", "opencv-contrib-python>=4.10,<5", "mediapipe>=0.10"],
    },
}

CORE_PACKAGES: list[str] = [
    "httpx>=0.27",
    "truststore>=0.10",
    "numpy>=1.26,<2.3",
    "PyQt6>=6.7",
    "psutil>=6.0",
    "pillow>=10.4",
    "mss>=9.0",
    "imagehash>=4.3",
    "opencv-contrib-python>=4.10,<5",
    "sounddevice>=0.5",
    'pyautogui>=0.9.54; sys_platform == "win32"',
]

_lock = threading.Lock()


def load_features() -> dict[str, bool]:
    with _lock:
        state = {k: bool(v["default"]) for k, v in FEATURE_CATALOG.items()}
        if FEATURES_PATH.is_file():
            try:
                raw = json.loads(FEATURES_PATH.read_text(encoding="utf-8-sig"))
                for k in state:
                    if k in raw:
                        state[k] = bool(raw[k])
            except Exception:
                pass
        return state


def save_features(state: dict[str, bool]) -> dict[str, bool]:
    cleaned = {k: bool(state.get(k, v["default"])) for k, v in FEATURE_CATALOG.items()}
    with _lock:
        FEATURES_PATH.parent.mkdir(parents=True, exist_ok=True)
        FEATURES_PATH.write_text(json.dumps(cleaned, indent=2), encoding="utf-8")
    return cleaned


def is_enabled(feature: str) -> bool:
    return bool(load_features().get(feature, False))


def set_feature(feature: str, enabled: bool) -> dict[str, bool]:
    if feature not in FEATURE_CATALOG:
        raise ValueError(f"Unknown feature: {feature}")
    state = load_features()
    state[feature] = bool(enabled)
    return save_features(state)


def packages_for_features(state: dict[str, bool] | None = None, *, include_gpu_voice: bool = False) -> list[str]:
    """Return deduplicated pip requirements for only the enabled features."""
    st = state if state is not None else load_features()
    pkgs = list(CORE_PACKAGES)
    for feat, enabled in st.items():
        if enabled and feat in FEATURE_CATALOG:
            pkgs.extend(FEATURE_CATALOG[feat]["packages"])
            if feat == "voice" and include_gpu_voice:
                pkgs.append("f5-tts>=1.1.0")
    return list(dict.fromkeys(pkgs))
