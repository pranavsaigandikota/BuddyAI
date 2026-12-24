"""Which microphone Buddy listens to: a chosen one, or Automatic.

Automatic starts with the Windows default. If that one is dead silent, such as a switched-off headset, Buddy looks for
one that works. Only volume is measured here. Nothing is recorded or saved.
"""
from __future__ import annotations

import ctypes
import logging
import sys
import time

import numpy as np
import sounddevice as sd

log = logging.getLogger("jarvis.audio")

DEAD_RMS = 0.0002          # a working microphone hears more than this even in a quiet room
_NOT_A_MIC = ("stereo mix", "steam streaming", "line in", "what u hear")


def available() -> list[dict]:
    """Microphones that Windows reports as connected, as ``{"index", "name", "default"}``."""
    apis = sd.query_hostapis()
    api = next((i for i, a in enumerate(apis) if "WASAPI" in a["name"]), sd.default.hostapi)
    if not 0 <= api < len(apis):
        return []
    default, seen, found = apis[api]["default_input_device"], set(), []
    for i, d in enumerate(sd.query_devices()):
        name = " ".join(str(d["name"]).split())
        if d["hostapi"] != api or d["max_input_channels"] < 1 or name in seen or any(x in name.lower() for x in _NOT_A_MIC):
            continue
        seen.add(name)
        found.append({"index": i, "name": name, "default": i == default})
    return found


def pick(name: str) -> dict | None:
    """The microphone called ``name``; the default one for "" or a microphone that is not connected."""
    mics = available()
    return next((m for m in mics if m["name"] == name), None) or next((m for m in mics if m["default"]), None) or (mics[0] if mics else None)


def _ready_this_thread() -> None:
    """Windows opens a microphone only from a thread that has started COM. Doing it twice is harmless."""
    if sys.platform == "win32":
        ctypes.windll.ole32.CoInitializeEx(None, 0)


def open_stream(index: int | None, rate: int, blocksize: int, callback) -> sd.InputStream:
    _ready_this_thread()
    extra = None
    if index is not None and "WASAPI" in sd.query_hostapis(sd.query_devices(index)["hostapi"])["name"]:
        extra = sd.WasapiSettings(auto_convert=True)     # Windows converts to the rate speech recognition needs
    stream = sd.InputStream(samplerate=rate, channels=1, dtype="float32", blocksize=blocksize, callback=callback,
                            device=index, extra_settings=extra)
    stream.start()
    return stream


def loudest(seconds: float = 1.5, skip: str = "") -> dict | None:
    """Listen to every microphone at the same time and return the one that hears the most, or None if all are silent."""
    levels: dict[str, list[float]] = {}
    streams = []
    mics = [m for m in available() if m["name"] != skip]
    for mic in mics:
        heard = levels[mic["name"]] = []
        try:
            streams.append(open_stream(mic["index"], 16000, 512,
                                       lambda data, *_, to=heard: to.append(float(np.sqrt(np.mean(data ** 2))))))
        except Exception as e:                           # in use, or a Bluetooth headset that is switched off
            log.info("could not try %s: %s", mic["name"], str(e).split(": ")[0])
    time.sleep(seconds)
    for stream in streams:
        try:
            stream.stop()
            stream.close()
        except Exception as e:
            log.info("a microphone did not close cleanly: %s", e)
    # The first moments are often a click. The loudest tenth counts, so a short sentence beats a steady hum.
    scores = {name: float(np.percentile(v[5:], 90)) for name, v in levels.items() if len(v) > 5}
    best = max(scores, key=scores.get, default=None)
    log.info("microphone levels: %s", ", ".join(f"{n} {v:.5f}" for n, v in scores.items()) or "none could be opened")
    return next(m for m in mics if m["name"] == best) if best and scores[best] > DEAD_RMS else None
