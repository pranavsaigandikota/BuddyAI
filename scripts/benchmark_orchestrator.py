"""Simulation of the experimental multi-model orchestrator.

Every model here is a ``MockAdapter`` with made-up latency and quality, and the app does not use this engine. Use it to
study the scheduling policy, not as a performance claim. ``benchmarks/run.py`` measures the real agent.

Compares three strategies under identical mixed + oscillating + burst traffic:
  1. adaptive_controller : Constrained Utility Router + Value-Density Eviction + Dwell/Cooldown + Dual Ascent
  2. static_large        : Static routing pinned to the largest model (high quality, high latency/cost)
  3. lru_eviction        : Greedy capability routing with pure LRU weight eviction (no dwell/cooldown/KV offload)

Run:
    .venv\\Scripts\\python.exe scripts\\benchmark_orchestrator.py
"""
from __future__ import annotations

import asyncio
import math
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator import (
    Capability,
    LagrangeMultipliers,
    MemoryConfig,
    MockAdapter,
    ModelPool,
    ModelSpec,
    OrchestratorEngine,
    ReasoningEffort,
    RequestSpec,
    SLOTargets,
)


def make_models() -> dict[str, ModelSpec]:
    return {
        "fast-3b": ModelSpec(
            id="fast-3b",
            pool=ModelPool.PINNED,
            mem_mb=1800,
            kv_mb_per_block=48.0,
            context_limit=4096,
            capabilities=frozenset({Capability.CHAT, Capability.TOOL_USE}),
            base_quality=0.75,
            base_cost=0.07,
            base_ttft_ms=190.0,
            base_tpot_ms=20.0,
            tau_load_ms=2200.0,
            provider="mock",
        ),
        "think-4b": ModelSpec(
            id="think-4b",
            pool=ModelPool.BURST,
            mem_mb=2000,
            kv_mb_per_block=48.0,
            context_limit=8192,
            capabilities=frozenset({Capability.CHAT, Capability.REASONING, Capability.TOOL_USE}),
            base_quality=0.90,
            base_cost=0.30,
            base_ttft_ms=440.0,
            base_tpot_ms=36.0,
            tau_load_ms=4200.0,
            provider="mock",
        ),
        "coder-3b": ModelSpec(
            id="coder-3b",
            pool=ModelPool.BURST,
            mem_mb=1950,
            kv_mb_per_block=48.0,
            context_limit=8192,
            capabilities=frozenset({Capability.CHAT, Capability.CODING, Capability.TOOL_USE}),
            base_quality=0.87,
            base_cost=0.19,
            base_ttft_ms=270.0,
            base_tpot_ms=26.0,
            tau_load_ms=3100.0,
            provider="mock",
        ),
    }


def make_workload(n: int = 80, seed: int = 42) -> list[dict]:
    rng = random.Random(seed)
    items: list[dict] = []
    for i in range(n):
        roll = rng.random()
        if i % 6 in (2, 3):
            # Oscillating burst between coding and reasoning
            if i % 2 == 0:
                cat, caps, think = "coding", frozenset({Capability.CHAT, Capability.CODING}), False
            else:
                cat, caps, think = "reasoning", frozenset({Capability.CHAT, Capability.REASONING}), True
        elif roll < 0.72:
            cat, caps, think = "chat", frozenset({Capability.CHAT}), False
        elif roll < 0.88:
            cat, caps, think = "coding", frozenset({Capability.CHAT, Capability.CODING}), False
        else:
            cat, caps, think = "reasoning", frozenset({Capability.CHAT, Capability.REASONING}), True
        items.append({
            "request_id": f"req-{i}",
            "prompt": f"Workload {cat} prompt #{i}",
            "session_id": f"sess-{i % 5}",
            "prefix_hash": f"pref-{cat}-{i % 4}",
            "task_category": cat,
            "required_capabilities": caps,
            "force_think": think,
            "estimated_tokens": 512,
        })
    return items


def percentile(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(math.ceil(p * len(s))) - 1))
    return s[idx]


async def run_strategy(name: str, workload: list[dict]) -> dict:
    clock_ms = [100_000.0]
    models = make_models()
    mock = MockAdapter(models)

    if name == "adaptive_controller":
        mem_cfg = MemoryConfig(total_vram_mb=4096, dwell_timer_ms=10_000.0, swap_cooldown_ms=4_000.0)
        mult = LagrangeMultipliers(lambda_c=0.35, lambda_l=0.45, lambda_s=0.65, lambda_p=0.20)
        ev_mode = "value_density"
    elif name == "static_large":
        mem_cfg = MemoryConfig(total_vram_mb=4096, dwell_timer_ms=0.0, swap_cooldown_ms=0.0)
        mult = LagrangeMultipliers(lambda_c=0.01, lambda_l=0.01, lambda_s=0.01, lambda_p=0.01)
        ev_mode = "lru"
    else:  # lru_eviction
        mem_cfg = MemoryConfig(total_vram_mb=4096, dwell_timer_ms=0.0, swap_cooldown_ms=0.0)
        mult = LagrangeMultipliers(lambda_c=0.05, lambda_l=0.05, lambda_s=0.05, lambda_p=0.05)
        ev_mode = "lru"

    engine = OrchestratorEngine(
        models=models,
        adapters={"mock": mock, "default": mock},
        memory_config=mem_cfg,
        multipliers=mult,
        slo_targets=SLOTargets(target_ttft_ms=800.0, target_cost=0.18, target_swap_rate=0.08),
        eviction_mode=ev_mode,
        clock_ms=lambda: clock_ms[0],
    )
    engine.memory.mark_resident("fast-3b", count_swap=False)

    ttfts: list[float] = []
    qualities: list[float] = []
    costs: list[float] = []
    degraded = 0

    for i, item in enumerate(workload):
        clock_ms[0] += 1800.0  # simulated inter-arrival time (1.8s)
        spec_kwargs = dict(item)
        if name == "static_large":
            spec_kwargs["metadata"] = {"preferred_model": "think-4b"}
            spec_kwargs["required_capabilities"] = frozenset({Capability.CHAT})
        req = RequestSpec(**spec_kwargs)
        try:
            resp = await engine.execute(req)
            effective_ttft = resp.ttft_ms + (resp.load_ms if resp.cold_loaded else 0.0)
            ttfts.append(effective_ttft)
            qualities.append(resp.verifier_score or 0.7)
            costs.append(resp.cost)
        except Exception:
            degraded += 1
        if name == "adaptive_controller" and (i + 1) % 10 == 0:
            engine.updater.step()

    avg_q = sum(qualities) / max(1, len(qualities))
    avg_c = sum(costs) / max(1, len(costs))
    return {
        "strategy": name,
        "p50_ttft_ms": round(percentile(ttfts, 0.50), 1),
        "p99_ttft_ms": round(percentile(ttfts, 0.99), 1),
        "swaps": engine.memory.total_swaps,
        "degraded": degraded,
        "avg_quality": round(avg_q, 3),
        "avg_cost": round(avg_c, 3),
        "quality_per_cost": round(avg_q / max(0.01, avg_c), 2),
    }


async def main() -> None:
    workload = make_workload(n=80, seed=42)
    print(f"{'Strategy':<22} {'p50 TTFT':>10} {'p99 TTFT':>10} {'Swaps':>7} {'Degraded':>9} {'Quality':>8} {'Cost':>7} {'Q/Cost':>8}")
    print("-" * 90)
    for strat in ("adaptive_controller", "static_large", "lru_eviction"):
        row = await run_strategy(strat, workload)
        print(
            f"{row['strategy']:<22} {row['p50_ttft_ms']:>8.1f}ms {row['p99_ttft_ms']:>8.1f}ms "
            f"{row['swaps']:>7d} {row['degraded']:>9d} {row['avg_quality']:>8.3f} {row['avg_cost']:>7.3f} {row['quality_per_cost']:>8.2f}"
        )


if __name__ == "__main__":
    asyncio.run(main())
