"""Adaptive hardware profiling, usage-learned model load/offload, and self-healing engine.

Designed for BuddyAI to run smoothly across wildly different PCs (4 GB RAM laptops
to 24 GB+ VRAM workstations) with zero manual tuning:

1. Profiles GPU/VRAM, RAM, CPU, disk, and Ollama version to derive safe VRAM budgets
   and optimal server flags (flash attention, q8_0 KV cache, context window, concurrency).
2. Learns per-model latency (TTFT, tok/s, load time), reliability, and task frequency in
   a local SQLite ledger (``data/runtime_state.db``) — strictly local, no telemetry sent out.
3. Plans proactive load/offload before power tasks (thinking/coding/vision) so models
   stay in VRAM instead of thrashing into system RAM, and evicts idle heavy models on
   low-memory PCs to keep the rest of the user's machine responsive.
4. Self-heals common issues automatically: locates/starts Ollama with tuned flags, detects
   outdated Ollama versions, checks disk space before pulls, unloads stuck/pressured models,
   and produces a structured verification report for startup health checks and beta support.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from config import DATA_DIR, LLM
import hw_setup

log = logging.getLogger("jarvis.runtime")

RUNTIME_DB = DATA_DIR / "runtime_state.db"


@dataclass(frozen=True)
class RuntimeProfile:
    tier_name: str
    num_ctx: int
    max_loaded_models: int
    num_parallel: int
    primary_keep_alive: int | str
    specialist_keep_alive: int | str
    idle_evict_s: float
    heavy_evict_s: float
    vram_budget_gb: float
    keep_embed_during_power_task: bool
    recommended_chat: str
    recommended_reasoning: str
    recommended_coding: str
    prompt_cache_mb: int = 512
    universal_default: str = hw_setup.DEFAULT_UNIVERSAL_MODEL

    def ollama_env(self) -> dict[str, str]:
        return {
            "OLLAMA_FLASH_ATTENTION": "1",
            "OLLAMA_KV_CACHE_TYPE": "q8_0",
            "OLLAMA_KEEP_ALIVE": str(self.primary_keep_alive),
            "OLLAMA_CONTEXT_LENGTH": str(self.num_ctx),
            "OLLAMA_MAX_LOADED_MODELS": str(self.max_loaded_models),
            "OLLAMA_NUM_PARALLEL": str(self.num_parallel),
            # Ollama passes this on to llama-server, which otherwise keeps up to 8 GB of old prompts in memory.
            "LLAMA_ARG_CACHE_RAM": os.environ.get("LLAMA_ARG_CACHE_RAM") or str(self.prompt_cache_mb),
        }


def build_runtime_profile(specs: hw_setup.HardwareSpecs | None = None) -> RuntimeProfile:
    """Compute an optimal, memory-safe Ollama runtime profile for the detected hardware."""
    specs = specs or hw_setup.detect_specs()
    return replace(_profile_for(specs), prompt_cache_mb=int(min(8192, max(256, specs.ram_gb * 64))))


def _profile_for(specs: hw_setup.HardwareSpecs) -> RuntimeProfile:
    rec = hw_setup.recommend_model(specs)
    vram = specs.vram_gb
    ram = specs.ram_gb

    if vram >= 12.0:
        return RuntimeProfile(
            tier_name=rec.tier,
            num_ctx=rec.num_ctx,
            max_loaded_models=2,
            num_parallel=3,
            primary_keep_alive=-1,
            specialist_keep_alive="15m",
            idle_evict_s=0.0,       # plenty of VRAM; stay warm forever
            heavy_evict_s=900.0,
            vram_budget_gb=round(max(2.0, vram - 1.2), 1),
            keep_embed_during_power_task=True,
            recommended_chat=rec.chat_model,
            recommended_reasoning=rec.reasoning_model,
            recommended_coding=rec.coding_model,
        )
    if vram >= 6.0:
        return RuntimeProfile(
            tier_name=rec.tier,
            num_ctx=rec.num_ctx,
            max_loaded_models=2,
            num_parallel=2,
            primary_keep_alive="30m",
            specialist_keep_alive="5m",
            idle_evict_s=1800.0,
            heavy_evict_s=300.0,
            vram_budget_gb=round(max(1.5, vram - 0.8), 1),
            keep_embed_during_power_task=True,
            recommended_chat=rec.chat_model,
            recommended_reasoning=rec.reasoning_model,
            recommended_coding=rec.coding_model,
        )
    if vram >= hw_setup.MIN_VRAM_GB:
        # Compact GPU (e.g. GTX 1650 4 GB): allow 2 slots so tiny nomic-embed-text (274 MB)
        # never evicts the main chat model; plan_memory_transition still prevents two large models.
        return RuntimeProfile(
            tier_name=rec.tier,
            num_ctx=rec.num_ctx,
            max_loaded_models=2 if vram >= 3.5 else 1,
            num_parallel=1,
            primary_keep_alive="15m",
            specialist_keep_alive="2m",
            idle_evict_s=900.0,
            heavy_evict_s=120.0,
            vram_budget_gb=round(max(1.0, vram - 0.5), 1),
            keep_embed_during_power_task=False,
            recommended_chat=rec.chat_model,
            recommended_reasoning=rec.reasoning_model,
            recommended_coding=rec.coding_model,
        )
    # CPU / integrated graphics: aggressively free RAM when idle
    return RuntimeProfile(
        tier_name=rec.tier,
        num_ctx=rec.num_ctx,
        max_loaded_models=1,
        num_parallel=1,
        primary_keep_alive="5m" if ram >= 8.0 else "2m",
        specialist_keep_alive="60s",
        idle_evict_s=300.0 if ram >= 8.0 else 120.0,
        heavy_evict_s=60.0,
        vram_budget_gb=0.0,
        keep_embed_during_power_task=False,
        recommended_chat=rec.chat_model,
        recommended_reasoning=rec.reasoning_model,
        recommended_coding=rec.coding_model,
    )


def detect_free_disk_gb(path: Path | None = None) -> float:
    try:
        target = str((path or DATA_DIR).resolve())
        usage = shutil.disk_usage(target)
        return round(usage.free / (1024**3), 2)
    except Exception:
        return 0.0


def detect_free_ram_gb() -> float:
    try:
        import psutil

        return round(psutil.virtual_memory().available / (1024**3), 2)
    except Exception:
        return 0.0


def detect_free_vram_gb() -> float:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            text=True,
            timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).strip()
        mib = float(out.splitlines()[0].strip())
        return round(mib / 1024.0, 2)
    except Exception:
        return 0.0


def has_disk_for_model(model_name: str, path: Path | None = None) -> tuple[bool, float, float]:
    """Return (ok, free_gb, required_gb) before pulling a model."""
    free_gb = detect_free_disk_gb(path)
    est_gb = hw_setup.estimated_model_vram_gb(model_name)
    required_gb = round(max(1.0, est_gb * 1.4 + 0.8), 2)
    if free_gb <= 0.0:
        return True, free_gb, required_gb
    return free_gb >= required_gb, free_gb, required_gb


def managed_models_dir() -> Path:
    """Single predictable folder for all downloaded AI models.

    Honors ``OLLAMA_MODELS`` if already set. Otherwise keeps existing models in
    ``~/.ollama/models`` if non-empty (so nothing is orphaned/re-downloaded), or
    uses ``%LOCALAPPDATA%\\BuddyAI\\models`` on fresh installs.
    """
    env_dir = os.environ.get("OLLAMA_MODELS")
    if env_dir:
        return Path(env_dir)
    default_ollama = Path.home() / ".ollama" / "models"
    if default_ollama.is_dir():
        try:
            if any(default_ollama.iterdir()):
                return default_ollama
        except OSError:
            pass
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        return Path(local_app) / "BuddyAI" / "models"
    return DATA_DIR / "models"


def list_models_detailed(host: str = LLM.host, timeout: float = 3.0) -> list[dict[str, Any]]:
    """Return installed Ollama models with name, size_gb, and whether it's an embedding model."""
    try:
        raw = list(_http_json(f"{host.rstrip('/')}/api/tags", timeout=timeout).get("models") or [])
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for m in raw:
        name = str(m.get("name") or "")
        if not name:
            continue
        size_b = int(m.get("size") or 0)
        out.append({
            "name": name,
            "size_gb": round(size_b / (1024**3), 2),
            "is_embed": _is_embed(name),
            "models_dir": str(managed_models_dir()),
        })
    out.sort(key=lambda x: (x["is_embed"], x["size_gb"], x["name"]))
    return out


def delete_model(model_name: str, host: str = LLM.host, timeout: float = 15.0) -> tuple[bool, str]:
    """Delete a downloaded model cleanly via Ollama's /api/delete endpoint."""
    name = (model_name or "").strip()
    if not name:
        return False, "No model name provided."
    _unload_model_sync(host, name, timeout=5.0)
    req = urllib.request.Request(
        f"{host.rstrip('/')}/api/delete",
        data=json.dumps({"name": name}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="DELETE",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            ledger.record_heal("model_deleted", f"Deleted {name}", resolved=True)
            return True, f"Deleted {name}."
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", "replace")
        return False, f"Could not delete {name} (HTTP {e.code}): {err[:160]}"
    except Exception as exc:
        return False, f"Could not delete {name}: {exc}"


def find_ollama_executable() -> str | None:
    exe = shutil.which("ollama")
    if exe:
        return exe
    candidates = [
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe"),
        os.path.expandvars(r"%ProgramFiles%\Ollama\ollama.exe"),
        "/opt/homebrew/bin/ollama",
        "/usr/local/bin/ollama",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def _http_json(url: str, payload: dict | None = None, timeout: float = 5.0) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read() or b"{}")


def _is_embed(name: str) -> bool:
    low = (name or "").lower()
    return "embed" in low or "bge-" in low


def _same_model(a: str, b: str) -> bool:
    return (a or "").strip().lower().removesuffix(":latest") == (b or "").strip().lower().removesuffix(":latest")


class ModelUsageLedger:
    """Local SQLite store that learns per-model speed, reliability, and usage patterns."""

    def __init__(self, db_path: Path = RUNTIME_DB) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS model_stats (
                    model TEXT NOT NULL,
                    category TEXT NOT NULL,
                    uses INTEGER NOT NULL DEFAULT 0,
                    failures INTEGER NOT NULL DEFAULT 0,
                    oom_events INTEGER NOT NULL DEFAULT 0,
                    reloads INTEGER NOT NULL DEFAULT 0,
                    avg_ttft_ms REAL NOT NULL DEFAULT 0.0,
                    avg_tok_s REAL NOT NULL DEFAULT 0.0,
                    avg_load_ms REAL NOT NULL DEFAULT 0.0,
                    last_used_at REAL NOT NULL DEFAULT 0.0,
                    last_error TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (model, category)
                );
                CREATE TABLE IF NOT EXISTS heal_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    kind TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    resolved INTEGER NOT NULL DEFAULT 1
                );
                """
            )

    @staticmethod
    def _ema(old: float, new: float, alpha: float = 0.35) -> float:
        if new <= 0.0:
            return old
        return new if old <= 0.0 else (alpha * new + (1.0 - alpha) * old)

    def record_run(
        self,
        model: str,
        category: str = "chat",
        *,
        ok: bool = True,
        ttft_ms: float = 0.0,
        tokens_per_sec: float = 0.0,
        load_ms: float = 0.0,
        oom: bool = False,
        error: str = "",
    ) -> None:
        if not model:
            return
        now = time.time()
        reloaded = 1 if load_ms > 1200.0 else 0
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM model_stats WHERE model=? AND category=?",
                (model, category),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO model_stats
                        (model, category, uses, failures, oom_events, reloads,
                         avg_ttft_ms, avg_tok_s, avg_load_ms, last_used_at, last_error)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        model, category,
                        1 if ok else 0,
                        0 if ok else 1,
                        1 if oom else 0,
                        reloaded,
                        max(0.0, ttft_ms),
                        max(0.0, tokens_per_sec),
                        max(0.0, load_ms),
                        now,
                        error[:240],
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE model_stats
                    SET uses=?, failures=?, oom_events=?, reloads=?,
                        avg_ttft_ms=?, avg_tok_s=?, avg_load_ms=?, last_used_at=?, last_error=?
                    WHERE model=? AND category=?
                    """,
                    (
                        int(row["uses"]) + (1 if ok else 0),
                        int(row["failures"]) + (0 if ok else 1),
                        int(row["oom_events"]) + (1 if oom else 0),
                        int(row["reloads"]) + reloaded,
                        round(self._ema(float(row["avg_ttft_ms"]), ttft_ms), 1),
                        round(self._ema(float(row["avg_tok_s"]) if row["avg_tok_s"] < 5000 else 0.0, tokens_per_sec), 2) if tokens_per_sec > 0 else row["avg_tok_s"],
                        round(self._ema(float(row["avg_load_ms"]), load_ms), 1),
                        now,
                        error[:240] if error else row["last_error"],
                        model, category,
                    ),
                )

    def record_heal(self, kind: str, detail: str, resolved: bool = True) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO heal_events (ts, kind, detail, resolved) VALUES (?, ?, ?, ?)",
                (time.time(), kind[:64], detail[:300], 1 if resolved else 0),
            )

    def get_stats(self, model: str | None = None) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if model:
                rows = conn.execute(
                    "SELECT * FROM model_stats WHERE model=? ORDER BY uses DESC", (model,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM model_stats ORDER BY uses DESC, last_used_at DESC"
                ).fetchall()
        return [dict(r) for r in rows]

    def recent_heals(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT ts, kind, detail, resolved FROM heal_events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def is_model_pressured(self, model: str, category: str = "chat", *, has_gpu: bool = False) -> bool:
        """True if learned history shows repeated OOM/failures or severe slowness on this PC."""
        rows = [r for r in self.get_stats(model) if r["category"] == category]
        if not rows:
            return False
        st = rows[0]
        if st["oom_events"] >= 1:
            return True
        total = st["uses"] + st["failures"]
        if total >= 3 and st["failures"] / max(1, total) >= 0.5:
            return True
        if has_gpu and st["uses"] >= 3 and 0.0 < st["avg_tok_s"] < 6.0:
            return True
        return False

    def best_learned_model(
        self,
        installed: list[str],
        category: str,
        specs: hw_setup.HardwareSpecs,
    ) -> str | None:
        """Pick the highest-scoring installed model that fits VRAM cleanly from learned usage."""
        candidates = [m for m in installed if not _is_embed(m)]
        if not candidates:
            return None
        stats_by_model = {
            r["model"]: r for r in self.get_stats() if r["category"] == category
        }
        scored: list[tuple[float, str]] = []
        for m in candidates:
            st = stats_by_model.get(m)
            if not st or st["uses"] < 2:
                continue
            if self.is_model_pressured(m, category, has_gpu=specs.vram_gb >= hw_setup.MIN_VRAM_GB):
                continue
            fits_bonus = 100.0 if hw_setup.model_fits_vram(m, specs) else -50.0
            reliability = st["uses"] / max(1, st["uses"] + st["failures"])
            speed_score = min(40.0, float(st["avg_tok_s"]) * 0.8) if st["avg_tok_s"] > 0 else 10.0
            ttft_penalty = min(25.0, float(st["avg_ttft_ms"]) / 400.0) if st["avg_ttft_ms"] > 0 else 0.0
            score = fits_bonus + (reliability * 30.0) + speed_score - ttft_penalty
            scored.append((score, m))
        if not scored:
            return None
        scored.sort(reverse=True)
        return scored[0][1]


def plan_memory_transition(
    target_model: str,
    loaded_models: list[dict[str, Any]],
    profile: RuntimeProfile,
    *,
    is_power_task: bool = False,
) -> list[str]:
    """Decide which currently loaded Ollama models to unload BEFORE loading ``target_model``."""
    to_unload: list[str] = []
    if not loaded_models:
        return to_unload

    non_target = [m for m in loaded_models if m.get("name") and not _same_model(m["name"], target_model)]
    if not non_target:
        return to_unload

    # Estimate target size + existing sizes in GB
    target_gb = hw_setup.estimated_model_vram_gb(target_model)
    used_other_gb = 0.0
    for m in non_target:
        sz_bytes = int(m.get("size_vram") or m.get("size") or 0)
        used_other_gb += sz_bytes / (1024**3)

    # 1. On compact GPUs (vram < 6 GB), unload other *chat* models immediately,
    #    keeping tiny embed models unless a power task needs the extra ~274 MB.
    if profile.vram_budget_gb > 0 and profile.vram_budget_gb < 5.5:
        for m in non_target:
            name = m["name"]
            if _is_embed(name):
                if is_power_task and not profile.keep_embed_during_power_task:
                    to_unload.append(name)
            else:
                to_unload.append(name)
        return to_unload

    # 2. On larger GPUs, only unload if keeping existing models would blow the VRAM budget.
    if profile.vram_budget_gb > 0 and (used_other_gb + target_gb) > profile.vram_budget_gb:
        # Unload largest non-embed models first, keeping target + tiny embed model if possible.
        non_target_sorted = sorted(
            non_target,
            key=lambda m: (1 if _is_embed(m["name"]) else 0, int(m.get("size_vram") or m.get("size") or 0)),
            reverse=True,
        )
        # Iterate non-embed largest first
        for m in [x for x in non_target_sorted if not _is_embed(x["name"])]:
            if (used_other_gb + target_gb) <= profile.vram_budget_gb:
                break
            to_unload.append(m["name"])
            used_other_gb -= int(m.get("size_vram") or m.get("size") or 0) / (1024**3)
        if (used_other_gb + target_gb) > profile.vram_budget_gb:
            for m in [x for x in non_target_sorted if _is_embed(x["name"])]:
                if not profile.keep_embed_during_power_task or (used_other_gb + target_gb) > profile.vram_budget_gb:
                    to_unload.append(m["name"])
                    used_other_gb -= int(m.get("size_vram") or m.get("size") or 0) / (1024**3)

    return to_unload


def _unload_model_sync(host: str, model: str, timeout: float = 10.0) -> bool:
    try:
        _http_json(f"{host.rstrip('/')}/api/generate", {"model": model, "keep_alive": 0}, timeout=timeout)
        return True
    except Exception:
        return False


def loaded_models_sync(host: str = LLM.host, timeout: float = 3.0) -> list[dict[str, Any]]:
    try:
        return list(_http_json(f"{host.rstrip('/')}/api/ps", timeout=timeout).get("models") or [])
    except Exception:
        return []


def prepare_for_model(
    target_model: str,
    *,
    is_power_task: bool = False,
    host: str = LLM.host,
    profile: RuntimeProfile | None = None,
) -> list[str]:
    """Proactively unload competing models so ``target_model`` fits cleanly in VRAM."""
    prof = profile or build_runtime_profile()
    loaded = loaded_models_sync(host)
    to_unload = plan_memory_transition(target_model, loaded, prof, is_power_task=is_power_task)
    unloaded: list[str] = []
    for name in to_unload:
        if _unload_model_sync(host, name):
            unloaded.append(name)
            log.info("auto-offloaded %s to keep %s inside VRAM budget", name, target_model)
    return unloaded


def keep_alive_for(model_name: str, *, primary_model: str = "", profile: RuntimeProfile | None = None) -> int | str:
    prof = profile or build_runtime_profile()
    if primary_model and _same_model(model_name, primary_model):
        return prof.primary_keep_alive
    if _is_embed(model_name):
        return prof.primary_keep_alive if prof.keep_embed_during_power_task else "5m"
    return prof.specialist_keep_alive


def choose_auto_model(
    user_text: str,
    *,
    primary_model: str,
    reasoning_model: str = "",
    coding_model: str = "",
    installed: list[str] | None = None,
    deep: bool = False,
    specs: hw_setup.HardwareSpecs | None = None,
    ledger_inst: ModelUsageLedger | None = None,
) -> tuple[str, str, bool]:
    """Select the fastest optimal model for a request using hardware fit + learned telemetry.

    Returns ``(model_name, reason_label, is_power_task)``.
    """
    import pc_tools

    specs = specs or hw_setup.detect_specs()
    lg = ledger_inst or ledger
    if installed is None:
        installed = sorted(pc_tools.installed_models())

    def _find(name: str) -> str | None:
        if not name:
            return None
        for cand in installed:
            if _same_model(cand, name):
                try:
                    from modes import mode_manager

                    ok, _ = mode_manager.policy().is_model_allowed(cand)
                    if not ok:
                        return None
                except Exception:
                    pass
                return cand
        return None

    if not deep and os.environ.get("JARVIS_NO_SWAP") == "1" and _find(primary_model):
        return _find(primary_model), "fast", False

    has_gpu = specs.vram_gb >= hw_setup.MIN_VRAM_GB
    task = "reasoning" if deep else pc_tools.classify_task(user_text)

    if task in ("coding", "reasoning"):
        target_name = coding_model if task == "coding" else reasoning_model
        hit = _find(target_name)
        if hit and not lg.is_model_pressured(hit, task, has_gpu=has_gpu):
            return hit, ("deep research" if deep else ("coding" if task == "coding" else "thinking")), True
        # Fall back to best learned model for that category if it fits cleanly
        learned = lg.best_learned_model(installed, task, specs)
        if learned:
            return learned, f"learned-{task}", not _same_model(learned, primary_model)

    # Normal realtime chat / computer-use: stay on primary fast model if healthy,
    # else pick the best learned / smallest VRAM-safe model.
    prim_hit = _find(primary_model)
    if prim_hit and not lg.is_model_pressured(prim_hit, "chat", has_gpu=has_gpu):
        return prim_hit, "fast", False

    learned_chat = lg.best_learned_model(installed, "chat", specs)
    if learned_chat:
        return learned_chat, "learned-fast", False

    for cand in (hw_setup.DEFAULT_UNIVERSAL_MODEL, "qwen2.5:1.5b", "qwen2.5:3b", "qwen2.5vl:3b"):
        hit = _find(cand)
        if hit and (not has_gpu or hw_setup.model_fits_vram(hit, specs)):
            return hit, "auto-fit", False

    if prim_hit:
        return prim_hit, "fallback", False
    non_embed = [m for m in installed if not _is_embed(m)]
    return (non_embed[0] if non_embed else primary_model), "fallback", False


def ensure_ollama_healthy(host: str = LLM.host, *, wait_s: float = 15.0) -> tuple[bool, list[str]]:
    """Verify Ollama responds; auto-locate & launch it with tuned VRAM flags if not."""
    actions: list[str] = []
    base = host.rstrip("/")
    try:
        _http_json(f"{base}/api/tags", timeout=2.0)
        return True, actions
    except Exception:
        pass

    exe = find_ollama_executable()
    if not exe:
        msg = "Ollama executable not found on this system."
        ledger.record_heal("ollama_missing", msg, resolved=False)
        return False, [msg]

    prof = build_runtime_profile()
    models_dir = managed_models_dir()
    try:
        models_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    env = {**os.environ, **prof.ollama_env(), "OLLAMA_MODELS": str(models_dir)}
    try:
        subprocess.Popen(
            [exe, "serve"],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env=env,
        )
        actions.append(f"Started Ollama with tuned flags (ctx={prof.num_ctx}, max_models={prof.max_loaded_models})")
    except Exception as exc:
        msg = f"Failed to launch Ollama: {exc}"
        ledger.record_heal("ollama_start_failed", msg, resolved=False)
        return False, [msg]

    deadline = time.time() + wait_s
    while time.time() < deadline:
        try:
            _http_json(f"{base}/api/tags", timeout=1.5)
            ledger.record_heal("ollama_started", actions[-1], resolved=True)
            return True, actions
        except Exception:
            time.sleep(0.5)

    msg = "Ollama did not respond within startup timeout."
    ledger.record_heal("ollama_timeout", msg, resolved=False)
    return False, actions + [msg]


def verify_and_heal(host: str = LLM.host, *, auto_start: bool = True) -> dict[str, Any]:
    """Full startup/on-demand self-check and repair report (safe for non-technical users)."""
    specs = hw_setup.detect_specs()
    prof = build_runtime_profile(specs)
    actions: list[str] = []
    warnings: list[str] = []

    free_disk = detect_free_disk_gb()
    free_ram = detect_free_ram_gb()
    free_vram = detect_free_vram_gb()

    if free_disk and free_disk < 2.5:
        warnings.append(f"Low disk space ({free_disk:.1f} GB free). At least 2.5 GB recommended.")
    if free_ram and free_ram < 1.2:
        warnings.append(f"Low free system RAM ({free_ram:.1f} GB available). Closing heavy apps will speed up Buddy.")

    base = host.rstrip("/")
    ollama_ok = False
    ollama_ver = ""
    if auto_start:
        ollama_ok, start_actions = ensure_ollama_healthy(base)
        actions.extend(start_actions)
    else:
        try:
            _http_json(f"{base}/api/tags", timeout=2.0)
            ollama_ok = True
        except Exception:
            ollama_ok = False

    installed_raw: list[dict[str, Any]] = []
    loaded_raw: list[dict[str, Any]] = []
    if ollama_ok:
        try:
            ollama_ver = str(_http_json(f"{base}/api/version", timeout=3.0).get("version") or "")
        except Exception:
            pass
        try:
            installed_raw = list(_http_json(f"{base}/api/tags", timeout=3.0).get("models") or [])
        except Exception:
            pass
        loaded_raw = loaded_models_sync(base)

        import ollama_client

        parsed = ollama_client._parse_semver(ollama_ver)
        if parsed and parsed < (0, 5, 0):
            warnings.append(
                f"Ollama {ollama_ver} is older than 0.5.0; compatibility mode is active. "
                "Update Ollama for native structured outputs and improved GPU speed."
            )

        # Check for oversized loaded models spilling into RAM on compact GPUs
        for m in loaded_raw:
            sz = int(m.get("size") or 0)
            sz_vram = int(m.get("size_vram") or 0)
            if sz > 0 and specs.vram_gb >= hw_setup.MIN_VRAM_GB and sz_vram < sz * 0.7:
                name = m.get("name", "?")
                warnings.append(
                    f"Loaded model {name} is spilling out of VRAM ({sz_vram / 1e9:.1f}/{sz / 1e9:.1f} GB on GPU). "
                    f"Switch to {prof.recommended_chat} for full GPU speed."
                )
    else:
        warnings.append("Ollama is not reachable yet.")

    installed_names = [m.get("name", "") for m in installed_raw if m.get("name")]
    chat_installed = [n for n in installed_names if not _is_embed(n)]
    has_embed = any(_is_embed(n) for n in installed_names)
    if ollama_ok and not chat_installed:
        warnings.append(f"No chat model installed yet. Buddy will recommend {prof.recommended_chat} (default floor: {prof.universal_default}).")
    if ollama_ok and not has_embed:
        warnings.append("Memory embedding model (nomic-embed-text) is missing.")
    from fit import changed, fitter

    actions.extend(fitter.report())
    if ollama_ok:
        try:
            import pc_tools

            tested = pc_tools._routing_cfg().get("fit_test")
            stale = changed(tested)
            if stale:
                warnings.append(f"{tested['model']} was tested on a different setup ({'; '.join(stale)}). Run scripts/fit_check.py again to be sure it still works.")
        except Exception:
            log.exception("could not compare with the last fit check")

    report = {
        "ok": ollama_ok and len(chat_installed) > 0,
        "ollama_ok": ollama_ok,
        "ollama_version": ollama_ver,
        "specs": asdict(specs),
        "free_ram_gb": free_ram,
        "free_vram_gb": free_vram,
        "free_disk_gb": free_disk,
        "profile": asdict(prof),
        "installed_models": installed_names,
        "loaded_models": [
            {
                "name": m.get("name", ""),
                "size_gb": round(int(m.get("size") or 0) / (1024**3), 2),
                "vram_gb": round(int(m.get("size_vram") or 0) / (1024**3), 2),
                "gpu_pct": round(100.0 * int(m.get("size_vram") or 0) / max(1, int(m.get("size") or 1)), 0),
            }
            for m in loaded_raw
        ],
        "actions_taken": actions,
        "warnings": warnings,
        "recent_heals": ledger.recent_heals(5),
        "top_learned_models": ledger.get_stats()[:5],
    }
    return report


def spoken_report(report: dict[str, Any], model: str) -> str:
    """The health check as a few sentences that can be read aloud: what works, what was repaired, what needs you."""
    fixed, problems = list(report.get("actions_taken") or []), list(report.get("warnings") or [])
    if not report.get("ollama_ok"):
        return " ".join(["My model engine, Ollama, isn't running, and I couldn't start it.", *fixed[-1:],
                         "Start Ollama, or reinstall it from ollama.com, then ask me again."])
    if not report.get("ok"):
        return "The engine is running, but no chat model is installed. " + " ".join(problems[:2])
    speed = next((s for s in ledger.get_stats(model) if 0 < (s.get("avg_tok_s") or 0) < 5000), None)
    said = [f"I'm running on {model}" + (f", at about {speed['avg_tok_s']:.0f} tokens a second lately." if speed else ".")]
    if fixed:
        said.append("I fixed this: " + " ".join(f if f.endswith(".") else f + "." for f in fixed))
    said.append("One thing needs attention: " + problems[0] if len(problems) == 1 else
                f"{len(problems)} things need attention. " + " ".join(problems) if problems else "Everything checks out.")
    return " ".join(said)


class IdleEvictor:
    """Background daemon that gently frees VRAM/RAM when models sit idle on constrained PCs."""

    def __init__(self, host: str = LLM.host, check_every_s: float = 30.0) -> None:
        self.host = host.rstrip("/")
        self.check_every_s = check_every_s
        self._last_use: dict[str, float] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def touch(self, model: str) -> None:
        if not model:
            return
        with self._lock:
            self._last_use[model] = time.time()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="model-evictor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def run_once(self, *, primary_model: str = "", profile: RuntimeProfile | None = None, now: float | None = None) -> list[str]:
        prof = profile or build_runtime_profile()
        if prof.idle_evict_s <= 0 and prof.heavy_evict_s <= 0:
            return []
        ts = now if now is not None else time.time()
        loaded = loaded_models_sync(self.host)
        evicted: list[str] = []
        for m in loaded:
            name = m.get("name") or ""
            if not name or _is_embed(name):
                continue
            with self._lock:
                last = self._last_use.get(name, 0.0)
            if last <= 0.0:
                continue
            idle_s = ts - last
            is_primary = bool(primary_model and _same_model(name, primary_model))
            limit = prof.idle_evict_s if is_primary else prof.heavy_evict_s
            if limit > 0 and idle_s >= limit:
                if _unload_model_sync(self.host, name):
                    evicted.append(name)
                    log.info("idle-evicted %s after %.0fs idle to keep PC responsive", name, idle_s)
                    ledger.record_heal("idle_evict", f"Freed {name} after {idle_s:.0f}s idle", resolved=True)
        return evicted

    def _loop(self) -> None:
        while not self._stop.wait(self.check_every_s):
            try:
                import pc_tools

                self.run_once(primary_model=pc_tools.chat_model())
            except Exception:
                pass


ledger = ModelUsageLedger()
evictor = IdleEvictor()
