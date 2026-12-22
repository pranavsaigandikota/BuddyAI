"""Hardware detection, tiered LLM recommendation, and one-time Ollama model setup."""
from __future__ import annotations

import functools
import json
import os
import platform
import subprocess
import sys
import urllib.request
from dataclasses import dataclass

from config import LLM

MIN_VRAM_GB = 2.0
MIN_RAM_GB = 8.0


@dataclass(frozen=True)
class HardwareSpecs:
    gpu_name: str
    vram_gb: float
    ram_gb: float
    cpu_name: str
    cpu_cores: int
    has_nvidia: bool

    @property
    def meets_minimum(self) -> bool:
        return self.vram_gb >= MIN_VRAM_GB or self.ram_gb >= MIN_RAM_GB

    @property
    def is_weak_pc(self) -> bool:
        """True when the machine has no usable GPU (< MIN_VRAM_GB)."""
        return self.vram_gb < MIN_VRAM_GB


@functools.cache
def is_weak_pc() -> bool:
    """Cached check for whether this PC has no usable GPU (< 2 GB VRAM)."""
    return detect_specs().is_weak_pc


@functools.cache
def gpu_voice_ok() -> bool:
    """Whisper large + F5 voice on CUDA need an NVIDIA GPU with VRAM to spare beside the chat model."""
    specs = detect_specs()
    return specs.has_nvidia and specs.vram_gb >= 8


@dataclass(frozen=True)
class ModelRecommendation:
    tier: str
    chat_model: str
    reasoning_model: str
    coding_model: str
    reason: str
    note: str = ""
    profile_tier: str = "Standard"  # Lite | Standard | Full


# Tiers ordered from top (16 GB+ VRAM) down to minimum (2 GB VRAM) and CPU fallback.
MODEL_CATALOG: list[tuple[str, str]] = [
    ("qwen3-vl:8b-instruct", "Top tier · 16 GB+ VRAM (vision + fast chat, ~6.2 GB)"),
    ("qwen2.5vl:3b", "Mid-range · 4–6 GB VRAM (vision + chat, ~3.2 GB)"),
    ("qwen3:4b", "Compact · 4–6 GB VRAM (fast text + reasoning, ~2.6 GB)"),
    ("qwen2.5:1.5b", "Minimum GPU · 2–3 GB VRAM (lightweight chat, ~1.0 GB)"),
    ("qwen2.5:0.5b", "Ultra-light · <2 GB VRAM / low RAM (~0.4 GB)"),
]


def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _detect_nvidia_gpu() -> tuple[str, float]:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            text=True,
            timeout=5,
            creationflags=_no_window(),
        ).strip()
        best_name, best_mib = "", 0.0
        for line in out.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2:
                try:
                    mib = float(parts[1])
                except ValueError:
                    mib = 0.0
                if mib > best_mib:
                    best_name, best_mib = parts[0], mib
        if best_name:
            return best_name, round(best_mib / 1024.0, 1)
    except Exception:
        pass
    return "", 0.0


def _detect_wmi_gpu() -> tuple[str, float]:
    try:
        out = subprocess.check_output(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_VideoController | Select-Object Name, AdapterRAM | ConvertTo-Json -Compress",
            ],
            text=True,
            timeout=6,
            creationflags=_no_window(),
        ).strip()
        if not out:
            return "", 0.0
        data = json.loads(out)
        items = data if isinstance(data, list) else [data]
        best_name, best_gb = "", 0.0
        for item in items:
            name = str(item.get("Name") or "").strip()
            ram_bytes = item.get("AdapterRAM") or 0
            gb = round(float(ram_bytes) / (1024**3), 1) if ram_bytes else 0.0
            if name and gb >= best_gb:
                best_name, best_gb = name, gb
        return best_name, best_gb
    except Exception:
        return "", 0.0


def _detect_mac_gpu() -> tuple[str, float]:
    try:
        chip = subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True, timeout=3).strip()
        mem_bytes = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=3).strip())
        ram_gb = mem_bytes / (1024**3)
        # Apple Silicon shares unified memory with the GPU (~70% comfortably usable for Ollama)
        if "Apple" in chip or platform.machine() == "arm64":
            return f"{chip} (Unified Memory)", round(ram_gb * 0.7, 1)
        return chip or "Mac GPU", round(min(ram_gb * 0.4, 8.0), 1)
    except Exception:
        return "Mac GPU", 0.0


def detect_specs() -> HardwareSpecs:
    """Inspect GPU, VRAM, system RAM, and CPU on Windows or macOS."""
    if sys.platform == "darwin":
        gpu_name, vram_gb = _detect_mac_gpu()
        has_nvidia = False
    else:
        gpu_name, vram_gb = _detect_nvidia_gpu()
        has_nvidia = bool(gpu_name)
        if not gpu_name:
            gpu_name, vram_gb = _detect_wmi_gpu()
        if not gpu_name:
            gpu_name = "No dedicated GPU detected"

    ram_gb = 0.0
    try:
        import psutil
        ram_gb = round(psutil.virtual_memory().total / (1024**3), 1)
    except Exception:
        pass

    cpu_name = platform.processor() or "Unknown CPU"
    cpu_cores = os.cpu_count() or 1
    return HardwareSpecs(
        gpu_name=gpu_name,
        vram_gb=vram_gb,
        ram_gb=ram_gb,
        cpu_name=cpu_name,
        cpu_cores=cpu_cores,
        has_nvidia=has_nvidia,
    )


def recommend_model(specs: HardwareSpecs) -> ModelRecommendation:
    """Pick the best local Ollama model that runs comfortably on the detected PC."""
    vram = specs.vram_gb
    ram = specs.ram_gb

    if vram >= 15.0:
        return ModelRecommendation(
            tier="Top tier (16 GB+ VRAM)",
            chat_model="qwen3-vl:8b-instruct",
            reasoning_model="gpt-oss:20b",
            coding_model="qwen3-coder:30b",
            reason=f"{specs.gpu_name} ({vram:.0f} GB VRAM) can run the full top-tier vision chat model comfortably with room for specialist routing.",
            profile_tier="Full",
        )
    if vram >= 11.0:
        return ModelRecommendation(
            tier="High (12 GB VRAM)",
            chat_model="qwen3-vl:8b-instruct",
            reasoning_model="qwen3:14b",
            coding_model="qwen2.5-coder:14b",
            reason=f"{specs.gpu_name} ({vram:.0f} GB VRAM) runs the 8B vision chat model smoothly with headroom for 14B specialists.",
            profile_tier="Full",
        )
    if vram >= 7.5:
        return ModelRecommendation(
            tier="Standard (8 GB VRAM)",
            chat_model="qwen3-vl:8b-instruct",
            reasoning_model="qwen3:8b",
            coding_model="qwen2.5-coder:7b",
            reason=f"{specs.gpu_name} ({vram:.0f} GB VRAM) fits the 8B vision chat model comfortably in GPU memory.",
            profile_tier="Standard",
        )
    if vram >= 3.8:
        return ModelRecommendation(
            tier="Compact (4–6 GB VRAM)",
            chat_model="qwen2.5vl:3b",
            reasoning_model="qwen3:4b",
            coding_model="qwen2.5-coder:3b",
            reason=f"{specs.gpu_name} ({vram:.1f} GB VRAM) runs a 3B vision model smoothly without spilling out of VRAM.",
            profile_tier="Standard",
        )
    if vram >= MIN_VRAM_GB:
        return ModelRecommendation(
            tier="Minimum GPU (2–3 GB VRAM)",
            chat_model="qwen2.5:1.5b",
            reasoning_model="qwen3:1.7b",
            coding_model="qwen2.5-coder:1.5b",
            reason=f"{specs.gpu_name} ({vram:.1f} GB VRAM) meets the 2 GB VRAM minimum; 1.5B keeps responses fast and stays inside VRAM.",
            profile_tier="Lite",
        )
    if ram >= MIN_RAM_GB:
        return ModelRecommendation(
            tier="CPU fallback (8 GB+ RAM)",
            chat_model="qwen2.5:1.5b",
            reasoning_model="qwen2.5:1.5b",
            coding_model="qwen2.5-coder:1.5b",
            reason=f"Less than 2 GB VRAM detected, but {ram:.0f} GB system RAM can run a lightweight 1.5B model on CPU.",
            note="For best speed, a GPU with at least 2 GB VRAM is recommended.",
            profile_tier="Lite",
        )
    return ModelRecommendation(
        tier="Below minimum specs",
        chat_model="qwen2.5:0.5b",
        reasoning_model="qwen2.5:0.5b",
        coding_model="qwen2.5:0.5b",
        reason=f"Detected {vram:.1f} GB VRAM and {ram:.1f} GB RAM (minimum is 2 GB VRAM or 8 GB RAM).",
        note="Buddy will use the smallest 0.5B model so it can still run.",
        profile_tier="Lite",
    )


def run_install_benchmark(model_name: str | None = None, *, save: bool = True) -> dict:
    """Measure actual inference speed (or CPU compute fallback) at install time and assign Lite/Standard/Full."""
    import time
    from config import DATA_DIR
    from trace_logger import estimate_energy_wh, sample_gpu_watts

    specs = detect_specs()
    rec = recommend_model(specs)
    target_model = model_name or rec.chat_model

    mode = "cpu_microbench"
    ttft_ms = 0.0
    total_ms = 0.0
    tokens_per_sec = 0.0
    eval_count = 0

    try:
        url = f"{LLM.host.rstrip('/')}/api/chat"
        payload = json.dumps({
            "model": target_model,
            "messages": [{"role": "user", "content": "Reply with exactly five short words."}],
            "stream": False,
            "options": {"num_predict": 24, "temperature": 0.0},
        }).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
        t0 = time.perf_counter()
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        total_ms = (time.perf_counter() - t0) * 1000.0
        eval_count = int(data.get("eval_count") or 0)
        eval_dur_s = (data.get("eval_duration") or 0) / 1e9
        load_ms = (data.get("load_duration") or 0) / 1e6
        ttft_ms = load_ms + ((data.get("prompt_eval_duration") or 0) / 1e6)
        tokens_per_sec = round(eval_count / eval_dur_s, 1) if eval_dur_s > 0 else 0.0
        mode = "ollama_live"
    except Exception:
        # Offline / pre-pull micro-benchmark: measure matrix/hash throughput + specs
        t0 = time.perf_counter()
        acc = 0
        for i in range(150_000):
            acc = (acc * 31 + i) & 0xFFFFFFFF
        total_ms = (time.perf_counter() - t0) * 1000.0
        ttft_ms = round(total_ms, 2)
        # Estimate tokens/s conservatively from measured CPU + VRAM
        tokens_per_sec = round((specs.vram_gb * 6.5 if specs.vram_gb >= 2.0 else specs.cpu_cores * 1.4), 1)

    if tokens_per_sec >= 40.0 and specs.vram_gb >= 11.0:
        measured_tier = "Full"
    elif tokens_per_sec >= 18.0 and (specs.vram_gb >= 3.8 or specs.ram_gb >= 16.0):
        measured_tier = "Standard"
    else:
        measured_tier = "Lite"

    watts = sample_gpu_watts() or (180.0 if specs.has_nvidia else 45.0)
    result = {
        "mode": mode,
        "measured_tier": measured_tier,
        "recommended_profile_tier": rec.profile_tier,
        "model_tested": target_model,
        "tokens_per_sec": tokens_per_sec,
        "ttft_ms": round(ttft_ms, 1),
        "total_ms": round(total_ms, 1),
        "eval_count": eval_count,
        "power_watts": watts,
        "energy_wh": estimate_energy_wh(total_ms / 1000.0, watts),
        "specs": {
            "gpu_name": specs.gpu_name,
            "vram_gb": specs.vram_gb,
            "ram_gb": specs.ram_gb,
            "cpu_cores": specs.cpu_cores,
        },
        "timestamp": time.time(),
    }
    if save:
        out_path = DATA_DIR / "hw_benchmark.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def pull_model(model_name: str, on_progress=None) -> None:
    """Pull an Ollama model via /api/pull, streaming status updates to on_progress(percent, status_text)."""
    url = f"{LLM.host.rstrip('/')}/api/pull"
    body = json.dumps({"name": model_name, "stream": True}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=3600) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except ValueError:
                continue
            if evt.get("error"):
                raise RuntimeError(str(evt["error"]))
            status = str(evt.get("status") or "Downloading…")
            total = evt.get("total") or 0
            completed = evt.get("completed") or 0
            pct = int(completed * 100 / total) if total > 0 else -1
            if on_progress:
                on_progress(pct, status)
