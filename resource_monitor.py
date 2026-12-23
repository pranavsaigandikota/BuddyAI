"""Live VRAM, RAM, battery, thermal, and heavy-app monitor with hysteresis.

Shrinks quickly when memory is needed or a game/editor starts, and waits
RECOVERY_HOLD_SECS of clear readings before growing back to avoid flip-flopping.
"""
from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Callable

import psutil

from config import LLM
import pc_tools

POLL_INTERVAL_SECS = 5.0
RECOVERY_HOLD_SECS = 45.0
LOW_FREE_VRAM_MIB = 1500
RECOVER_FREE_VRAM_MIB = 3000
HIGH_RAM_PCT = 88.0
RECOVER_RAM_PCT = 82.0
HOT_GPU_C = 83
COOL_GPU_C = 76
QUIET_CTX = 4096

# Actual games and heavy GPU editors (excludes passive launchers like Steam).
HEAVY_APPS: dict[str, str] = {
    "blender.exe": "Blender",
    "blender": "Blender",
    "adobe premiere pro.exe": "Premiere Pro",
    "afterfx.exe": "After Effects",
    "resolve.exe": "DaVinci Resolve",
    "photoshop.exe": "Photoshop",
    "unrealeditor.exe": "Unreal Engine",
    "unity.exe": "Unity",
    "obs64.exe": "OBS Studio",
    "cyberpunk2077.exe": "Cyberpunk 2077",
    "valorant-win64-shipping.exe": "Valorant",
    "cs2.exe": "Counter-Strike 2",
    "eldenring.exe": "Elden Ring",
    "gta5.exe": "GTA V",
    "javaw.exe": "",  # too generic to treat as a game
    "fortniteclient-win64-shipping.exe": "Fortnite",
    "r5apex.exe": "Apex Legends",
    "overwatch.exe": "Overwatch",
    "dota2.exe": "Dota 2",
    "league of legends.exe": "League of Legends",
    "bg3.exe": "Baldur's Gate 3",
    "bg3_dx11.exe": "Baldur's Gate 3",
    "helldivers2.exe": "Helldivers 2",
    "cod.exe": "Call of Duty",
    "starfield.exe": "Starfield",
}

SMALL_MODEL_PREFERENCE = (
    "qwen3.5:2b",
    "qwen2.5:1.5b",
    "qwen3:4b",
    "qwen2.5vl:3b",
    "qwen2.5:0.5b",
)


@dataclass(frozen=True)
class ResourceSnapshot:
    vram_used_mib: int = 0
    vram_total_mib: int = 0
    gpu_temp_c: int = 0
    ram_used_gb: float = 0.0
    ram_total_gb: float = 0.0
    ram_pct: float = 0.0
    on_battery: bool = False
    heavy_app: str = ""
    idle_secs: float = 0.0
    paused: bool = False
    override: bool = False
    downshifted: bool = False
    quiet_mode: bool = False
    bg_paused: bool = False
    reason: str = ""
    small_model: str = ""


def _query_nvidia() -> tuple[int, int, int]:
    """Return (used_mib, total_mib, temp_c), or (0, 0, 0) if no NVIDIA GPU."""
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total,temperature.gpu", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        line = (r.stdout or "").strip().splitlines()[0]
        parts = [p.strip() for p in line.split(",")]
        return int(float(parts[0])), int(float(parts[1])), int(float(parts[2])) if len(parts) > 2 else 0
    except Exception:
        return 0, 0, 0


def _detect_heavy_app() -> str:
    try:
        for proc in psutil.process_iter(["name"]):
            name = (proc.info.get("name") or "").lower()
            label = HEAVY_APPS.get(name)
            if label:
                return label
    except Exception:
        pass
    return ""


def _idle_seconds() -> float:
    if sys.platform != "win32":
        return 0.0
    try:
        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            millis = ctypes.windll.kernel32.GetTickCount() - lii.dwTime
            return max(0.0, millis / 1000.0)
    except Exception:
        pass
    return 0.0


def find_small_model(current_model: str) -> str:
    """Return an installed Ollama model smaller than current_model, or ""."""
    try:
        req = urllib.request.Request(f"{LLM.host.rstrip('/')}/api/tags")
        with urllib.request.urlopen(req, timeout=3) as resp:
            models = json.loads(resp.read() or b"{}").get("models", [])
    except Exception:
        return ""
    installed = {m.get("name", ""): int(m.get("size", 0)) for m in models if m.get("name")}
    cur_size = installed.get(current_model, 0)
    for pref in SMALL_MODEL_PREFERENCE:
        if pref in installed and pref != current_model:
            if not cur_size or installed[pref] < cur_size:
                return pref
    # Fallback: smallest non-embed model under 3.5 GB
    candidates = [
        (sz, name) for name, sz in installed.items()
        if name != current_model and "embed" not in name and 0 < sz < 3_500_000_000
    ]
    if candidates:
        candidates.sort()
        return candidates[0][1]
    return ""


class ResourceMonitor:
    """Background monitor for VRAM, RAM, battery, temperature, and heavy apps."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._listeners: list[Callable[[ResourceSnapshot], None]] = []
        self._paused = False
        self._override = False
        self._downshifted = False
        self._quiet_mode = False
        self._bg_paused = False
        self._reason = ""
        self._small_model = ""
        self._clear_since: float | None = None
        self._snapshot = ResourceSnapshot()

    @property
    def snapshot(self) -> ResourceSnapshot:
        with self._lock:
            return self._snapshot

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def bg_paused(self) -> bool:
        with self._lock:
            return self._bg_paused

    def subscribe(self, fn: Callable[[ResourceSnapshot], None]) -> None:
        with self._lock:
            self._listeners.append(fn)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="resource-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def set_paused(self, paused: bool) -> ResourceSnapshot:
        with self._lock:
            self._paused = paused
        if paused:
            threading.Thread(target=self._unload_all_chat, daemon=True).start()
        return self.sample_once()

    def set_override(self, override: bool) -> ResourceSnapshot:
        with self._lock:
            self._override = override
            if override:
                self._downshifted = False
                self._quiet_mode = False
                self._reason = ""
                self._clear_since = None
        return self.sample_once()

    def effective_model(self, default_model: str) -> tuple[str, int, str]:
        """Return (model, num_ctx, note) respecting Quiet mode and auto-downshift."""
        snap = self.snapshot
        if snap.override:
            return default_model, pc_tools.effective_ctx(), ""
        if snap.downshifted:
            small = snap.small_model or find_small_model(default_model)
            ctx = min(QUIET_CTX, pc_tools.effective_ctx()) if snap.quiet_mode else pc_tools.effective_ctx()
            if small and small != default_model:
                return small, ctx, snap.reason
            if snap.quiet_mode:
                return default_model, min(QUIET_CTX, pc_tools.effective_ctx()), snap.reason
        return default_model, pc_tools.effective_ctx(), ""

    @staticmethod
    def _unload_all_chat() -> None:
        try:
            loaded = [m.get("name", "") for m in pc_tools._ollama("/api/ps").get("models", [])]
        except Exception:
            return
        for name in loaded:
            if name and "embed" not in name:
                pc_tools.unload(name)

    def _evaluate(
        self,
        vram_used: int,
        vram_total: int,
        gpu_temp: int,
        ram_pct: float,
        on_battery: bool,
        heavy_app: str,
        now: float,
    ) -> tuple[bool, bool, bool, str]:
        """Apply hysteresis: shrink immediately, grow back only after RECOVERY_HOLD_SECS."""
        free_vram = max(0, vram_total - vram_used) if vram_total > 0 else 0
        vram_low = vram_total > 0 and (free_vram < LOW_FREE_VRAM_MIB or vram_used >= pc_tools.VRAM_CAP_MIB)
        vram_ok = vram_total == 0 or (free_vram >= RECOVER_FREE_VRAM_MIB and vram_used < pc_tools.VRAM_CAP_MIB - 1000)
        hot = gpu_temp >= HOT_GPU_C
        cool = gpu_temp == 0 or gpu_temp <= COOL_GPU_C

        if self._paused:
            return False, False, True, "Buddy is paused"
        if self._override:
            return False, False, False, ""

        # Shrink immediately on any pressure signal.
        trigger_reason = ""
        quiet = False
        if heavy_app:
            trigger_reason = f"Switched to small model because {heavy_app} is running"
        elif vram_low:
            trigger_reason = "Switched to small model because free VRAM is low"
        elif on_battery:
            trigger_reason = "Quiet mode: laptop is on battery"
            quiet = True
        elif hot:
            trigger_reason = f"Quiet mode: GPU is warm ({gpu_temp}°C)"
            quiet = True

        bg_paused = ram_pct >= HIGH_RAM_PCT or on_battery or hot or bool(heavy_app)

        if trigger_reason:
            self._clear_since = None
            return True, quiet, bg_paused, trigger_reason

        # Already downshifted: require sustained clear conditions before growing back.
        if self._downshifted:
            clear = vram_ok and cool and not on_battery and not heavy_app and ram_pct < RECOVER_RAM_PCT
            if clear:
                if self._clear_since is None:
                    self._clear_since = now
                if now - self._clear_since >= RECOVERY_HOLD_SECS:
                    self._clear_since = None
                    return False, False, bg_paused, ""
            else:
                self._clear_since = None
            return True, self._quiet_mode, bg_paused, self._reason

        return False, False, bg_paused, ""

    def sample_once(self) -> ResourceSnapshot:
        vram_used, vram_total, gpu_temp = _query_nvidia()
        vm = psutil.virtual_memory()
        ram_used_gb = round(vm.used / (1024 ** 3), 1)
        ram_total_gb = round(vm.total / (1024 ** 3), 1)
        ram_pct = round(vm.percent, 0)
        batt = psutil.sensors_battery()
        on_battery = bool(batt and not batt.power_plugged)
        heavy_app = _detect_heavy_app()
        idle_secs = _idle_seconds()
        now = time.monotonic()

        with self._lock:
            was_down = self._downshifted
            downshifted, quiet, bg_paused, reason = self._evaluate(
                vram_used, vram_total, gpu_temp, ram_pct, on_battery, heavy_app, now
            )
            self._downshifted = downshifted
            self._quiet_mode = quiet
            self._bg_paused = bg_paused
            self._reason = reason
            if downshifted and not was_down:
                self._small_model = find_small_model(pc_tools.chat_model())
            elif not downshifted:
                self._small_model = ""
            snap = ResourceSnapshot(
                vram_used_mib=vram_used,
                vram_total_mib=vram_total,
                gpu_temp_c=gpu_temp,
                ram_used_gb=ram_used_gb,
                ram_total_gb=ram_total_gb,
                ram_pct=ram_pct,
                on_battery=on_battery,
                heavy_app=heavy_app,
                idle_secs=idle_secs,
                paused=self._paused,
                override=self._override,
                downshifted=downshifted,
                quiet_mode=quiet,
                bg_paused=bg_paused,
                reason=reason,
                small_model=self._small_model,
            )
            self._snapshot = snap
            listeners = list(self._listeners)

        for fn in listeners:
            try:
                fn(snap)
            except Exception:
                pass
        return snap

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.sample_once()
            self._stop.wait(POLL_INTERVAL_SECS)


monitor = ResourceMonitor()
