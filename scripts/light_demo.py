"""Walk the Govee bulb through JARVIS's states (fake voice levels), then restore it.

    python scripts/light_demo.py            # full demo (~20 s)
    python scripts/light_demo.py --glow     # pretend the bulb is unreachable (prints the fallback frames)
"""
import logging
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s", datefmt="%H:%M:%S")

from core import Status, bus, state  # noqa: E402
from light import LightSync  # noqa: E402


class Fake:
    playback_rms = 0.0
    level = 0.0


fake = Fake()
light = LightSync(fake, fake)
if "--glow" in sys.argv:
    light.cfg = {"ip": "10.0.0.250", "device": "none"}
    frames = []
    bus.on("light_frame", frames.append)
light.start()
time.sleep(2.5 if "--glow" not in sys.argv else 6)
print("backend:", light.bulb.name if light.bulb else "screen glow")
print("before:", light._read())


def phase(status, seconds, voice=None):
    print(f"-> {status}")
    state.set_status(status)
    end = time.time() + seconds
    while time.time() < end:
        t = time.time()
        if voice == "speak":  # syllable-ish bursts
            fake.playback_rms = max(0.0, 0.14 * math.sin(t * 2 * math.pi * 3.3)) * (0.6 + 0.4 * math.sin(t * 1.7))
        elif voice == "mic":
            fake.level = 0.06 if (t % 1.6) < 0.8 else 0.005
        time.sleep(0.02)
    fake.playback_rms = fake.level = 0.0


bus.emit("wake", None)
time.sleep(0.4)
phase(Status.LISTENING, 3.5, "mic")
phase(Status.TRANSCRIBING, 1.0)
phase(Status.THINKING, 3.0)
phase(Status.ACTING, 2.0)
phase(Status.SPEAKING, 5.0, "speak")
phase(Status.IDLE, 3.5)
print("after:", light._read())
if "--glow" in sys.argv:
    print(f"glow frames: {len(frames)}  sample: {frames[:3]} ... last={frames[-1] if frames else None}")
