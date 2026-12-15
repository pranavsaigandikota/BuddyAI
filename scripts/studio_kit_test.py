"""Exercise blender_kit/studio_blender.py directly (no LLM): set -> shot previews -> one shot video -> title -> edit."""
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from studio import BLENDER, run_blender  # noqa: E402

OUT = ROOT / "logs" / "studio_kit"
OUT.mkdir(parents=True, exist_ok=True)

SET = {
    "mood": "golden_hour", "ground": "grass", "fog": 0.2,
    "characters": [
        {"name": "Bolt", "kind": "robot", "color": "#e0e6ee", "at": [0, 0], "facing": 0},
        {"name": "Pip", "kind": "animal", "color": "#c8894a", "at": [2.5, 4], "facing": 180},
    ],
    "props": [
        {"kind": "tree", "at": [-5, 6]}, {"kind": "tree", "at": [6, 9]}, {"kind": "pine", "at": [-9, 14]},
        {"kind": "rock", "at": [3, -3]}, {"kind": "house", "at": [-2, 16], "yaw": 180}, {"kind": "mountain", "at": [10, 60]},
        {"kind": "flower", "at": [1, 2], "color": "#ff5fa0"}, {"kind": "flower", "at": [-1, 3], "color": "#ffd84a"},
        {"kind": "campfire", "at": [-3, 3]}, {"kind": "cloud", "at": [-10, 40]},
    ],
}
SHOTS = [
    {"id": "s1", "seconds": 4, "subject": "Bolt", "size": "wide", "angle": "high", "side": "front_left", "lens": 28, "move": "crane_down", "amount": 0.6,
     "actions": [{"who": "Bolt", "do": "walk", "from": [0, 0, 0], "to": [0, 3.2, 0], "yaw0": 0, "yaw1": 0, "start": 0, "end": 1}]},
    {"id": "s2", "seconds": 3, "subject": "Pip", "size": "medium", "angle": "low", "side": "front", "lens": 50, "move": "push_in", "amount": 0.6,
     "start": [{"who": "Bolt", "at": [0, 3.2], "yaw": 0}],
     "actions": [{"who": "Pip", "do": "jump", "from": [2.5, 4, 0], "to": [2.5, 4, 0], "yaw0": 180, "yaw1": 180}]},
    {"id": "s3", "seconds": 4, "subject": "Bolt", "size": "close", "angle": "eye", "side": "front_right", "lens": 85, "move": "orbit_left", "amount": 0.5,
     "start": [{"who": "Bolt", "at": [0, 3.2], "yaw": 0}],
     "actions": [{"who": "Bolt", "do": "wave", "from": [0, 3.2, 0], "to": [0, 3.2, 0], "yaw0": 0, "yaw1": -40}]},
]


def main() -> None:
    t0 = time.time()
    blend = OUT / "set.blend"
    print("set:", run_blender({"kind": "set", "set": SET, "out": str(blend)}, None, OUT / "job_set.json"))
    for s in SHOTS:
        r = run_blender({"kind": "shot", "shot": s, "preview": True, "out": str(OUT / s["id"])}, blend, OUT / f"job_{s['id']}_p.json")
        print(s["id"], "preview:", r)
    r = run_blender({"kind": "shot", "shot": SHOTS[0], "out": str(OUT / "s1"), "samples": 16}, blend, OUT / "job_s1.json")
    print("s1 video:", r, f"{time.time() - t0:.1f}s")
    r = run_blender({"kind": "title", "text": "THE LITTLE ROBOT", "subtitle": "a JARVIS studio test", "seconds": 2, "out": str(OUT / "title.mp4")},
                    None, OUT / "job_title.json")
    print("title:", r)
    r = run_blender({"kind": "edit", "clips": [str(OUT / "title.mp4"), str(OUT / "s1.mp4")], "out": str(OUT / "final.mp4")}, None, OUT / "job_edit.json")
    print("edit:", r, f"total {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
