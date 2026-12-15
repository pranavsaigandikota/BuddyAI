"""Check what coordinate format qwen3-vl returns for UI elements on the current screen."""
import base64
import io
import json
import sys
import time

import httpx
import mss
from PIL import Image, ImageDraw

targets = sys.argv[1:] or ["the Windows Start button on the taskbar", "the clock in the taskbar"]
with mss.mss() as s:
    mon = s.monitors[1]
    shot = s.grab(mon)
img = Image.frombytes("RGB", shot.size, shot.rgb)
small = img.copy()
small.thumbnail((1280, 1280))
buf = io.BytesIO()
small.save(buf, "JPEG", quality=85)
b64 = base64.b64encode(buf.getvalue()).decode()
print("screen", img.size, "sent", small.size)
draw = ImageDraw.Draw(img)
for t in targets:
    t0 = time.perf_counter()
    r = httpx.post("http://127.0.0.1:11434/api/chat", timeout=60, json={
        "model": "qwen3-vl:8b-instruct", "stream": False, "keep_alive": -1, "think": False,
        "options": {"temperature": 0, "num_predict": 60, "num_ctx": 8192},
        "format": {"type": "object", "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}}, "required": ["x", "y"]},
        "messages": [{"role": "user", "images": [b64],
                      "content": f"Locate {t}. Answer with the center point as JSON {{\"x\":..,\"y\":..}} using coordinates normalized to 0-1000."}],
    }).json()
    p = json.loads(r["message"]["content"])
    px, py = p["x"] / 1000 * img.width, p["y"] / 1000 * img.height
    print(f"{t!r}: {p} -> pixel ({px:.0f},{py:.0f}) in {time.perf_counter() - t0:.1f}s")
    draw.ellipse((px - 14, py - 14, px + 14, py + 14), outline="red", width=4)
img.thumbnail((1600, 1600))
img.save("logs/grounding_probe.png")
