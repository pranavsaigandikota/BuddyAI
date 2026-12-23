"""Let other programs on this PC go first: give the GPU back as soon as it gets tight, and wait until there is room."""
from __future__ import annotations

import subprocess
import threading
import time


def free_mb() -> int | None:
    """Free GPU memory, or None without an NVIDIA GPU."""
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"], capture_output=True, text=True,
                             timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        return int(out.split()[0])
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None


def wait_for_room(need_mb: int, steady_s: float = 15, probe=free_mb, sleep=time.sleep) -> float:
    """Block until ``need_mb`` has been free for ``steady_s`` without a break. Returns the seconds waited."""
    waited = calm = 0.0
    while True:
        free = probe()
        if free is None:
            return waited
        calm = calm + 3 if free >= need_mb else 0.0
        if calm > steady_s:
            return waited
        sleep(3)
        waited += 3


class Yield:
    """Calls ``stop`` once when less than ``floor_mb`` of GPU memory is free."""

    def __init__(self, stop, floor_mb: int, probe=free_mb, every_s: float = 1.0) -> None:
        self.stop, self.floor, self.probe, self.every, self.fired, self._end = stop, floor_mb, probe, every_s, False, threading.Event()

    def _watch(self) -> None:
        while not self._end.wait(self.every):
            free = self.probe()
            if free is not None and free < self.floor:
                self.fired = True
                self.stop()
                return

    def __enter__(self):
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_e) -> None:
        self._end.set()
        self._thread.join(15)
