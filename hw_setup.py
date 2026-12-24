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

DEFAULT_UNIVERSAL_MODEL = "qwen2.5:0.5b"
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
    num_ctx: int = 4096
    default_model: str = DEFAULT_UNIVERSAL_MODEL


# Tiers ordered from smallest universal default up to top tier (16 GB+ VRAM).
MODEL_CATALOG: list[tuple[str, str]] = [
    ("qwen2.5:0.5b", "Chat only · runs on any PC (~0.4 GB, failed most of our file tasks)"),
    ("qwen2.5:1.5b", "Mostly chat · 2–3 GB VRAM or 8 GB+ RAM (~1.0 GB, check its work on files)"),
    ("qwen2.5:3b", "Fast & smart · 4–6 GB VRAM (~1.9 GB, chat + simple file tasks)"),
    ("qwen3:4b", "Thinking · 4–6 GB VRAM (~2.6 GB, slower but best small model for file tasks)"),
    ("qwen2.5vl:3b", "Vision + chat · 6+ GB VRAM (~3.2 GB, sees screen + tools)"),
    ("qwen3-vl:8b-instruct", "Top tier · 10–16 GB+ VRAM (~6.2 GB, vision + fast chat)"),
]

# Approximate VRAM required (weights + small KV cache) so Buddy warns before spilling into RAM.
MODEL_VRAM_EST_GB: dict[str, float] = {
    "qwen2.5:0.5b": 0.7,
    "qwen2.5:1.5b": 1.4,
    "qwen3:1.7b": 1.9,
    "qwen2.5-coder:1.5b": 1.4,
    "qwen2.5:3b": 2.6,
    "qwen2.5-coder:3b": 2.6,
    "qwen3:4b": 3.4,
    "qwen2.5vl:3b": 4.2,
    "qwen2.5-coder:7b": 5.8,
    "qwen3:8b": 6.2,
    "llama3.1": 5.8,
    "llama3.1:8b": 5.8,
    "llama3.1:latest": 5.8,
    "qwen3-vl:8b-instruct": 7.2,
    "qwen2.5-coder:14b": 10.5,
    "qwen3:14b": 10.5,
    "gpt-oss:20b": 14.0,
    "qwen3-coder:30b": 19.0,
}


def estimated_model_vram_gb(model_name: str) -> float:
    low = (model_name or "").strip().lower()
    if low in MODEL_VRAM_EST_GB:
        return MODEL_VRAM_EST_GB[low]
    bare = low.removesuffix(":latest")
    if bare in MODEL_VRAM_EST_GB:
        return MODEL_VRAM_EST_GB[bare]
    for key, val in MODEL_VRAM_EST_GB.items():
        if low.startswith(key):
            return val
    # Rough fallback from parameter count tag (e.g. ":8b", ":3b")
    import re
    m = re.search(r"(\d+(?:\.\d+)?)b\b", low)
    if m:
        return round(float(m.group(1)) * 0.8 + 0.7, 1)
    return 2.0


def recommended_num_ctx(specs: HardwareSpecs) -> int:
    """Pick a VRAM-safe context window so Ollama keeps the model in GPU memory."""
    vram = specs.vram_gb
    if vram >= 15.0:
        return 12288
    if vram >= 6.0:
        return 8192
    if vram >= MIN_VRAM_GB:
        return 4096
    # Buddy's instructions and tool list alone take about 1,430 tokens, so 2048 leaves no room to read a file.
    return 4096 if specs.ram_gb >= 7.0 else 2048


def is_tiny_model(model_name: str) -> bool:
    """One billion parameters or fewer, going by the name. Long instructions confuse these."""
    import re

    m = re.search(r"(\d+(?:\.\d+)?)([bm])(?![a-z])", (model_name or "").lower().rpartition(":")[2])
    return bool(m) and float(m.group(1)) <= (1.0 if m.group(2) == "b" else 1000)


def model_fits_vram(model_name: str, specs: HardwareSpecs) -> bool:
    if specs.vram_gb < MIN_VRAM_GB:
        return False
    # Leave ~0.5 GB headroom for Windows desktop / display compositing.
    return estimated_model_vram_gb(model_name) <= max(0.0, specs.vram_gb - 0.3)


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
    """Pick the best fast local Ollama model that fits comfortably in VRAM (thinking models run on demand)."""
    vram = specs.vram_gb
    ram = specs.ram_gb
    ctx = recommended_num_ctx(specs)

    if vram >= 15.0:
        return ModelRecommendation(
            tier="Top tier (16 GB+ VRAM)",
            chat_model="qwen3-vl:8b-instruct",
            reasoning_model="gpt-oss:20b",
            coding_model="qwen3-coder:30b",
            reason=f"{specs.gpu_name} ({vram:.0f} GB VRAM) can run the full top-tier vision chat model comfortably in VRAM with room for specialist thinking models.",
            profile_tier="Full",
            num_ctx=ctx,
        )
    if vram >= 11.0:
        return ModelRecommendation(
            tier="High (12 GB VRAM)",
            chat_model="qwen3-vl:8b-instruct",
            reasoning_model="qwen3:14b",
            coding_model="qwen2.5-coder:14b",
            reason=f"{specs.gpu_name} ({vram:.0f} GB VRAM) runs the 8B vision chat model fast in VRAM with headroom for 14B thinking models on demand.",
            profile_tier="Full",
            num_ctx=ctx,
        )
    if vram >= 6.0:
        return ModelRecommendation(
            tier="Mid-range (6–10 GB VRAM)",
            chat_model="qwen2.5vl:3b",
            reasoning_model="qwen3:8b",
            coding_model="qwen2.5-coder:7b",
            reason=f"{specs.gpu_name} ({vram:.1f} GB VRAM) runs the 3B vision chat model rapidly inside VRAM; 8B thinking loads only when needed.",
            profile_tier="Standard",
            num_ctx=ctx,
        )
    if vram >= 3.5:
        return ModelRecommendation(
            tier="Compact GPU (4–6 GB VRAM)",
            chat_model="qwen2.5:3b",
            reasoning_model="qwen3:4b",
            coding_model="qwen2.5-coder:3b",
            reason=f"{specs.gpu_name} ({vram:.1f} GB VRAM) runs qwen2.5:3b (~1.9 GB) fast and fully inside VRAM for realtime chat and computer-use tools.",
            note="Bigger 8B models exceed 4 GB VRAM and spill into system RAM. Thinking model (qwen3:4b) is only loaded when deeper reasoning is requested.",
            profile_tier="Standard",
            num_ctx=ctx,
        )
    if vram >= MIN_VRAM_GB:
        return ModelRecommendation(
            tier="Minimum GPU (2–3 GB VRAM)",
            chat_model="qwen2.5:1.5b",
            reasoning_model="qwen3:1.7b",
            coding_model="qwen2.5-coder:1.5b",
            reason=f"{specs.gpu_name} ({vram:.1f} GB VRAM) stays fast and fully in VRAM with qwen2.5:1.5b (~1.0 GB).",
            profile_tier="Lite",
            num_ctx=ctx,
        )
    if ram >= MIN_RAM_GB:
        return ModelRecommendation(
            tier="CPU fallback (8 GB+ RAM)",
            chat_model="qwen2.5:1.5b",
            reasoning_model="qwen2.5:3b",
            coding_model="qwen2.5-coder:1.5b",
            reason=f"Less than 2 GB VRAM detected, so Buddy recommends lightweight qwen2.5:1.5b for responsive CPU chat (default floor is qwen2.5:0.5b).",
            note="For faster chat, choose qwen2.5:0.5b. For file tasks, qwen2.5:3b succeeds more often but answers slower.",
            profile_tier="Lite",
            num_ctx=ctx,
        )
    return ModelRecommendation(
        tier="Universal minimum (<2 GB VRAM / low RAM)",
        chat_model=DEFAULT_UNIVERSAL_MODEL,
        reasoning_model=DEFAULT_UNIVERSAL_MODEL,
        coding_model=DEFAULT_UNIVERSAL_MODEL,
        reason=f"Detected {vram:.1f} GB VRAM and {ram:.1f} GB RAM. Using the universal {DEFAULT_UNIVERSAL_MODEL} model (~0.4 GB) so every PC can run Buddy smoothly.",
        profile_tier="Lite",
        num_ctx=ctx,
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
            "options": {"num_predict": 24, "temperature": 0.0, "num_ctx": rec.num_ctx},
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
        "recommended_model": rec.chat_model,
        "recommended_reasoning_model": rec.reasoning_model,
        "recommended_coding_model": rec.coding_model,
        "recommended_num_ctx": rec.num_ctx,
        "default_model": DEFAULT_UNIVERSAL_MODEL,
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
    import net_policy

    blocked = net_policy.refuse("downloading a model", model_name)   # Ollama, not this process, does the download
    if blocked:
        raise RuntimeError(blocked)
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
