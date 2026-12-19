"""Dry-run validation for the phone chat channel (no full JARVIS / Ollama required).

Checks: server binds, bad token → 401, good token /api/message accepted by a loopback brain.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import os

os.environ.setdefault("PYTHONNOUSERSITE", "1")
os.environ["JARVIS_PHONE_CHAT"] = "1"
os.environ["JARVIS_PHONE_CHAT_HOST"] = "127.0.0.1"
os.environ["JARVIS_PHONE_CHAT_PORT"] = "18765"  # avoid clashing with a live JARVIS


class FakeReady(threading.Event):
    pass


class FakeBrain:
    def __init__(self) -> None:
        self.seen: list[tuple[str, str]] = []

    def submit(self, text: str, source: str = "voice") -> None:
        self.seen.append((text, source))
        from core import bus
        bus.emit("user_text", text)
        bus.emit("reply_delta", "pong:")
        bus.emit("reply_done", f"pong: {text}")


class FakeJarvis:
    def __init__(self) -> None:
        self.ready = FakeReady()
        self.ready.set()
        self.brain = FakeBrain()

    def send_text(self, text: str) -> None:
        self.brain.submit(text, "text")


def main() -> int:
    import httpx
    from phone_chat import AUTH_PATH, phone_chat_token, start_phone_chat, stop_phone_chat
    from wake_lan import wol_report
    from phone_share import drive_status

    print("=== WoL report ===")
    print(json.dumps(wol_report(), indent=2)[:800])
    print("\n=== Drive status ===")
    print(json.dumps(drive_status(), indent=2))

    j = FakeJarvis()
    url = start_phone_chat(j)
    assert url, "server failed to start"
    print(f"\nServer: {url}")
    token = phone_chat_token()
    print(f"Token file: {AUTH_PATH}")

    # give uvicorn a moment
    for _ in range(50):
        try:
            r = httpx.get(f"{url}/api/health", timeout=0.5)
            if r.status_code == 200:
                break
        except Exception:
            time.sleep(0.1)
    else:
        print("FAIL: health never came up")
        stop_phone_chat()
        return 1

    bad = httpx.get(f"{url}/api/status", headers={"X-Jarvis-Token": "wrong"}, timeout=5)
    assert bad.status_code == 401, bad.status_code
    print("PASS: bad token → 401")

    good = httpx.get(f"{url}/api/status", headers={"X-Jarvis-Token": token}, timeout=5)
    assert good.status_code == 200, good.text
    print("PASS: good token → status")

    msg = httpx.post(
        f"{url}/api/message",
        headers={"X-Jarvis-Token": token, "Content-Type": "application/json"},
        json={"text": "phone channel dry-run"},
        timeout=5,
    )
    assert msg.status_code == 200, msg.text
    time.sleep(0.2)
    assert j.brain.seen and j.brain.seen[-1][0] == "phone channel dry-run", j.brain.seen
    assert j.brain.seen[-1][1] == "phone"
    print("PASS: message → brain.submit(..., 'phone')")

    wol = httpx.get(f"{url}/api/wol", headers={"X-Jarvis-Token": token}, timeout=5)
    assert wol.status_code == 200
    print("PASS: /api/wol")

    stop_phone_chat()
    print("\nALL PASS (local dry-run). Install Tailscale to reach this from your phone.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
