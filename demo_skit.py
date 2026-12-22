"""Screen-aware demo video skit generator using current workspace context and voice persona."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from config import DATA_DIR


def generate_screen_skit(
    topic: str,
    screen_context: str,
    *,
    voice: str = "butcher",
    duration_s: int = 20,
    save: bool = True,
) -> dict[str, Any]:
    """Compose a structured 3-beat screen-aware demo skit + narration script."""
    ctx_line = (screen_context or "Desktop workspace").strip().splitlines()[0][:120]
    beats = [
        {
            "beat": 1,
            "duration_s": max(4, duration_s // 3),
            "visual": f"Close-up screen capture of {ctx_line}",
            "narration": f"Look at what's on screen right now: {topic}. Let's handle it locally in seconds.",
        },
        {
            "beat": 2,
            "duration_s": max(5, duration_s // 3),
            "visual": "BuddyAI safety gate approval + tool execution overlay",
            "narration": "Buddy checks the CaMeL safety gate, snapshots undo, and runs the task on-device.",
        },
        {
            "beat": 3,
            "duration_s": max(4, duration_s - 2 * max(4, duration_s // 3)),
            "visual": "Verified result + phone notification confirmation",
            "narration": "Done, verified, and logged locally with zero cloud lock-in.",
        },
    ]
    skit = {
        "title": f"BuddyAI Demo: {topic}",
        "voice": voice,
        "duration_s": duration_s,
        "screen_context": ctx_line,
        "beats": beats,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if save:
        out_dir = DATA_DIR / "demos"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"skit_{int(time.time())}.json"
        out_path.write_text(json.dumps(skit, indent=2), encoding="utf-8")
        skit["path"] = str(out_path)
    return skit
