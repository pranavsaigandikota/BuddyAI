"""Procedural futuristic UI sounds (no audio files). Played on the speaker's effects channel,
which is mixed into the output but never counts as JARVIS speaking."""
from __future__ import annotations

import numpy as np

from core import Status, bus, settings

SR = 24000


def _env(n: int, attack: float = 0.004, decay: float = 6.0) -> np.ndarray:
    t = np.arange(n) / SR
    a = np.clip(t / attack, 0, 1)
    return a * np.exp(-decay * t / max(t[-1], 1e-3))


def _sweep(f0: float, f1: float, dur: float, vol: float = 0.2, decay: float = 5.0, shimmer: float = 0.25) -> np.ndarray:
    n = int(SR * dur)
    freq = np.geomspace(f0, f1, n)
    phase = 2 * np.pi * np.cumsum(freq) / SR
    vib = 1 + 0.004 * np.sin(2 * np.pi * 38 * np.arange(n) / SR)
    wave = np.sin(phase * vib) + shimmer * np.sin(2 * phase) + 0.08 * np.sin(3.01 * phase)
    return (vol * wave * _env(n, decay=decay) / (1 + shimmer)).astype(np.float32)


def _gap(ms: float) -> np.ndarray:
    return np.zeros(int(SR * ms / 1000), np.float32)


def _seq(*parts: np.ndarray) -> np.ndarray:
    return np.concatenate(parts).astype(np.float32)


def _mix(a: np.ndarray, b: np.ndarray, offset_ms: float = 0) -> np.ndarray:
    off = int(SR * offset_ms / 1000)
    out = np.zeros(max(a.size, off + b.size), np.float32)
    out[: a.size] += a
    out[off : off + b.size] += b
    return out


SOUNDS: dict[str, np.ndarray] = {
    # rising "bwoop" + glassy ping: I'm listening
    "wake": _mix(_sweep(480, 1150, 0.13, 0.20, decay=3), _sweep(1720, 1760, 0.16, 0.07, decay=7), 90),
    # "boop-boop": got it, thinking
    "ack": _seq(_sweep(900, 880, 0.045, 0.14, decay=4), _gap(25), _sweep(1320, 1300, 0.05, 0.12, decay=4)),
    # tiny digital tick: running a tool
    "tool": _seq(_sweep(2100, 1900, 0.02, 0.08, decay=9, shimmer=0.0), _gap(30), _sweep(2600, 2500, 0.02, 0.06, decay=9, shimmer=0)),
    # soft descending bloop: your turn
    "your_turn": _sweep(1050, 760, 0.09, 0.07, decay=5),
    # nobody spoke after wake
    "timeout": _sweep(700, 420, 0.12, 0.07, decay=4),
    "on": _sweep(650, 1150, 0.07, 0.12, decay=4),
    "off": _sweep(950, 480, 0.08, 0.12, decay=4),
    "stop": _sweep(380, 170, 0.14, 0.16, decay=4),
    "error": _seq(_sweep(240, 220, 0.09, 0.13, decay=3, shimmer=0.6), _gap(50), _sweep(200, 180, 0.11, 0.13, decay=3, shimmer=0.6)),
    # taking control: quick rising triple with a sub thump
    "engage": _mix(
        _seq(*[np.concatenate([_sweep(f, f * 1.04, 0.05, 0.11, decay=5), _gap(18)]) for f in (440, 660, 990)]),
        _sweep(110, 70, 0.22, 0.18, decay=3, shimmer=0.0),
    ),
    # the ghost cursor pressing something
    "click": _sweep(3200, 2900, 0.018, 0.045, decay=10, shimmer=0.0),
    # task finished: two bright pings
    "complete": _seq(_sweep(1320, 1330, 0.07, 0.10, decay=5), _gap(30), _sweep(1980, 2000, 0.14, 0.09, decay=4)),
    # boot arpeggio with a shimmer tail
    "online": _mix(
        _seq(*[np.concatenate([_sweep(f, f * 1.01, 0.07, 0.12, decay=4), _gap(15)]) for f in (523, 659, 784, 1047)]),
        _sweep(2093, 2110, 0.45, 0.05, decay=4),
        250,
    ),
}


class SoundFX:
    def __init__(self, speaker) -> None:
        self.speaker = speaker
        self._last_status = None
        bus.on("boot_done", lambda _: self.play("online"))
        bus.on("wake", lambda _: self.play("wake"))
        bus.on("tool", lambda _: self.play("tool"))
        bus.on("listen_timeout", lambda _: self.play("timeout"))
        bus.on("follow_up_open", lambda _: self.play("your_turn"))
        bus.on("stopped", lambda _: self.play("stop"))
        bus.on("agent_start", lambda _: self.play("engage"))
        bus.on("agent_click", lambda _: self.play("click"))
        bus.on("agent_result", lambda r: self.play({"done": "complete", "failed": "error"}.get(r["status"], "")))
        bus.on("status", self._on_status)
        for name in ("mic_enabled", "camera_enabled", "screen_enabled", "tts_enabled", "wake_word_required"):
            bus.on(f"setting:{name}", lambda v: self.play("on" if v else "off"))
        bus.on("setting:sfx_enabled", lambda v: self.play("on", force=True) if v else None)

    def _on_status(self, payload: dict) -> None:
        status = payload.get("status")
        if status == Status.TRANSCRIBING and self._last_status != Status.TRANSCRIBING:
            self.play("ack")
        elif status == Status.ERROR and self._last_status != Status.ERROR:
            self.play("error")
        self._last_status = status

    def play(self, name: str, force: bool = False) -> None:
        if (settings.sfx_enabled or force) and name in SOUNDS:
            self.speaker.play_fx(SOUNDS[name])
