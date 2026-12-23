"""Unit and adversarial async tests for the Multi-Model Orchestrator package."""
from __future__ import annotations

import asyncio
import time
import pytest

from orchestrator import (
    AdapterError,
    AgingPriorityQueue,
    BreakerConfig,
    Capability,
    CapacityDegradedError,
    CircuitState,
    DeadlineExceededError,
    DualAscentUpdater,
    LagrangeMultipliers,
    MemoryConfig,
    MockAdapter,
    ModelPool,
    ModelSpec,
    OrchestratorEngine,
    ReasoningEffort,
    RequestSpec,
    SLOTargets,
    SingleFlightLoader,
    SlidingWindowCircuitBreaker,
    TelemetryCollector,
    TelemetryEvent,
    TieredMemoryController,
)


def _sample_models() -> dict[str, ModelSpec]:
    return {
        "fast-3b": ModelSpec(
            id="fast-3b",
            pool=ModelPool.PINNED,
            mem_mb=1800,
            kv_mb_per_block=64.0,
            context_limit=4096,
            capabilities=frozenset({Capability.CHAT, Capability.TOOL_USE}),
            base_quality=0.72,
            base_cost=0.08,
            base_ttft_ms=180.0,
            base_tpot_ms=20.0,
            tau_load_ms=2000.0,
            provider="mock",
        ),
        "think-4b": ModelSpec(
            id="think-4b",
            pool=ModelPool.BURST,
            mem_mb=2000,
            kv_mb_per_block=64.0,
            context_limit=8192,
            capabilities=frozenset({Capability.CHAT, Capability.REASONING, Capability.TOOL_USE}),
            base_quality=0.88,
            base_cost=0.28,
            base_ttft_ms=420.0,
            base_tpot_ms=36.0,
            tau_load_ms=4200.0,
            provider="mock",
        ),
        "coder-3b": ModelSpec(
            id="coder-3b",
            pool=ModelPool.BURST,
            mem_mb=1900,
            kv_mb_per_block=64.0,
            context_limit=8192,
            capabilities=frozenset({Capability.CHAT, Capability.CODING, Capability.TOOL_USE}),
            base_quality=0.85,
            base_cost=0.18,
            base_ttft_ms=260.0,
            base_tpot_ms=26.0,
            tau_load_ms=3000.0,
            provider="mock",
        ),
    }


def test_single_flight_thundering_herd_and_isolated_caller_timeout():
    loader = SingleFlightLoader()
    active = 0
    max_active = 0
    started = 0

    async def fake_load(model_id: str, deadline_s: float) -> float:
        nonlocal active, max_active, started
        started += 1
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.08)
        active -= 1
        return 80.0

    async def _run():
        # 20 concurrent cold-start requests + 1 short-deadline impatient caller
        # Even when the impatient caller is the leader and times out, the shielded
        # single-flight load completes cleanly for all 20 healthy waiters!
        impatient = asyncio.create_task(loader.load("think-4b", fake_load, deadline_ms=15.0))
        healthy = [
            asyncio.create_task(loader.load("think-4b", fake_load, deadline_ms=2000.0))
            for _ in range(20)
        ]
        with pytest.raises(DeadlineExceededError):
            await impatient
        results = await asyncio.gather(*healthy)
        assert started == 1
        assert max_active == 1
        assert loader.load_calls == 1
        assert loader.coalesced_waiters == 20
        assert len(results) == 20
        assert all(load_ms > 0 for load_ms, _ in results)

    asyncio.run(_run())


def test_hysteresis_no_thrash_under_oscillating_traffic():
    now = [100_000.0]
    models = _sample_models()
    mem = TieredMemoryController(
        models,
        MemoryConfig(
            total_vram_mb=4096,
            dwell_timer_ms=15_000.0,
            swap_cooldown_ms=5_000.0,
        ),
        clock_ms=lambda: now[0],
    )
    mem.mark_resident("fast-3b", count_swap=False)
    mem.mark_resident("think-4b", count_swap=True)

    # Oscillate immediately to coder-3b: blocked by swap cooldown (T_cd)
    p1 = mem.plan_and_evict("coder-3b")
    assert p1.ok is False
    assert p1.abort_reason == "swap_cooldown_active"
    assert p1.retry_after_ms > 0
    assert mem.is_resident("think-4b") is True

    # Advance past T_cd (6s) but still inside T_dwell (15s): blocked by dwell timer!
    now[0] += 6_000.0
    p2 = mem.plan_and_evict("coder-3b")
    assert p2.ok is False
    assert p2.abort_reason == "dwell_timer_protected"
    assert mem.is_resident("think-4b") is True
    assert mem.is_resident("fast-3b") is True  # pinned pool never evicted!

    # Advance past T_dwell (16s total): swap now succeeds cleanly & pins stay safe
    now[0] += 10_000.0
    p3 = mem.plan_and_evict("coder-3b")
    assert p3.ok is True
    assert "think-4b" in p3.evicted_weights
    assert "fast-3b" not in p3.evicted_weights


def test_kv_first_before_weight_eviction_and_value_density_order():
    now = [100_000.0]
    models = _sample_models()
    models["burst-hot"] = ModelSpec(
        id="burst-hot", pool=ModelPool.BURST, mem_mb=1000, kv_mb_per_block=128.0, tau_load_ms=5000.0, provider="mock"
    )
    models["burst-cold"] = ModelSpec(
        id="burst-cold", pool=ModelPool.BURST, mem_mb=1000, kv_mb_per_block=128.0, tau_load_ms=1000.0, provider="mock"
    )
    mem = TieredMemoryController(
        models,
        MemoryConfig(total_vram_mb=2400, host_kv_mb=256, nvme_kv_mb=512, dwell_timer_ms=1000.0, swap_cooldown_ms=0.0),
        clock_ms=lambda: now[0],
    )
    mem.mark_resident("burst-hot", count_swap=False)
    mem.mark_resident("burst-cold", count_swap=False)
    # Allocate 300 MB of unpinned KV blocks (total used = 2000 weights + 300 KV = 2300 MB)
    b1 = mem.allocate_kv("burst-hot", "s1", "pref-a", num_blocks=1, pin_active=False)
    b2 = mem.allocate_kv("burst-cold", "s2", "pref-b", num_blocks=2, pin_active=False)
    mem.release_kv(b1 + b2)

    now[0] += 5_000.0

    # Asking for 200 MB extra KV MUST offload KV blocks FIRST and evict ZERO weights!
    p_kv = mem.plan_and_evict("burst-hot", extra_kv_mb=200.0, prefix_hash="pref-a")
    assert p_kv.ok is True
    assert len(p_kv.offloaded_kv_blocks) >= 1
    assert p_kv.evicted_weights == []
    assert p_kv.reused_prefix_blocks == b1

    # Now force a weight eviction for coder-3b (1900 MB): burst-cold has LOWER EvictScore -> evicted first!
    def stats_fn(mid: str) -> tuple[float, float, float]:
        if mid == "burst-hot":
            return (10.0, 0.9, 5000.0)
        return (0.1, 0.1, 1000.0)

    p_wt = mem.plan_and_evict("coder-3b", stats_fn=stats_fn)
    assert p_wt.ok is True
    assert p_wt.evicted_weights[0] == "burst-cold"


def test_circuit_breaker_open_half_open_and_recovery():
    now = [0.0]
    transitions = []
    cb = SlidingWindowCircuitBreaker(
        "think-4b",
        config=BreakerConfig(
            window_s=30.0,
            min_samples=4,
            failure_rate_threshold=0.5,
            oom_trip_count=1,
            p99_stall_ms=5000.0,
            p99_stall_trip_count=2,
            open_duration_s=10.0,
            half_open_probes=2,
        ),
        on_transition=lambda m, old, new, reason: transitions.append((old, new, reason)),
        clock=lambda: now[0],
    )

    assert cb.state == CircuitState.CLOSED
    cb.record_success(120.0)
    cb.record_failure("error_5xx")
    cb.record_failure("timeout")
    cb.record_success(140.0)
    # 2/4 = 50% failures -> OPEN
    assert cb.state == CircuitState.OPEN
    assert cb.allow_request() is False

    # Before cooldown expires, stays OPEN
    now[0] += 5.0
    assert cb.allow_request() is False

    # After cooldown -> HALF_OPEN allows 2 probes
    now[0] += 6.0
    assert cb.state == CircuitState.HALF_OPEN
    assert cb.allow_request() is True
    assert cb.allow_request() is True
    assert cb.allow_request() is False  # bounded probes

    # Both probes succeed -> CLOSED!
    cb.record_success(100.0)
    cb.record_success(110.0)
    assert cb.state == CircuitState.CLOSED

    # Single OOM trips straight back to OPEN
    cb.record_failure("oom")
    assert cb.state == CircuitState.OPEN
    assert any(t[1] == CircuitState.OPEN for t in transitions)
    assert any(t[1] == CircuitState.CLOSED for t in transitions)


def test_lagrangian_dual_ascent_and_ewma_updates():
    models = _sample_models()
    tel = TelemetryCollector(models)
    mult = LagrangeMultipliers(lambda_c=0.2, lambda_l=0.2, lambda_s=0.2, lambda_p=0.2)
    targets = SLOTargets(
        target_cost=0.15, target_ttft_ms=500.0, target_swap_rate=0.05, target_queue_pressure=0.20,
        eta_c=0.10, eta_l=0.10, eta_s=0.10, eta_p=0.10,
    )
    updater = DualAscentUpdater(tel, mult, targets)

    # Simulate severe SLO violations across cost, latency, swaps, and queue pressure
    for _ in range(10):
        tel.emit(TelemetryEvent(kind="route", model_id="think-4b", data={"routing_ms": 0.4, "queue_pressure": 0.8}))
        tel.emit(
            TelemetryEvent(
                kind="inference",
                model_id="think-4b",
                data={"ttft_ms": 1800.0, "tpot_ms": 40.0, "cost": 0.45, "cache_hit": False, "cold_loaded": True},
            )
        )
    before = mult.snapshot()
    after = updater.step()
    assert after["lambda_c"] > before["lambda_c"]
    assert after["lambda_l"] > before["lambda_l"]
    assert after["lambda_s"] > before["lambda_s"]
    assert after["lambda_p"] > before["lambda_p"]

    # EWMA updates for q_hat and tau_load
    q0 = tel.q_hat("fast-3b", "chat")
    tel.update_quality("fast-3b", "chat", 1.0, alpha=0.5)
    assert tel.q_hat("fast-3b", "chat") > q0

    t0 = tel.tau_load_ms("think-4b")
    tel.update_load_time("think-4b", 1000.0, alpha=0.5)
    assert tel.tau_load_ms("think-4b") < t0


def test_warm_effort_escalation_beats_cold_swap_and_fallback_deadline():
    models = _sample_models()
    mock = MockAdapter(models)
    engine = OrchestratorEngine(
        models=models,
        adapters={"mock": mock, "default": mock},
        memory_config=MemoryConfig(total_vram_mb=4096, dwell_timer_ms=0.0, swap_cooldown_ms=0.0),
        multipliers=LagrangeMultipliers(lambda_c=0.15, lambda_l=0.35, lambda_s=1.20, lambda_p=0.10),
    )
    # Keep fast-3b warm & think-4b cold
    engine.memory.mark_resident("fast-3b", count_swap=False)

    req = RequestSpec(
        request_id="r-warm",
        prompt="Explain a tricky concept simply",
        required_capabilities=frozenset({Capability.CHAT}),
        slo_ttft_ms=800.0,
        reasoning_effort=ReasoningEffort.LOW,
    )
    decision = engine.router.route(req)
    assert decision.selected_model == "fast-3b"
    assert decision.cold_swap_needed is False

    # Inject 5xx fault on fast-3b -> engine transparently falls back to another healthy candidate!
    mock.inject_fault("fast-3b", AdapterError("boom", status_code=503, kind="error_5xx"), count=1)

    async def _run():
        resp = await engine.execute(req)
        assert resp.model_id != "fast-3b"
        assert resp.escalated is True

        # Expired deadline fails immediately with DeadlineExceededError
        expired = RequestSpec(
            request_id="r-exp",
            prompt="too late",
            deadline_ms=1.0,
            created_at_ms=time.monotonic() * 1000.0 - 5000.0,
        )
        with pytest.raises(DeadlineExceededError):
            await engine.execute(expired)

    asyncio.run(_run())


def test_aging_priority_queue_prevents_starvation():
    async def _run():
        q = AgingPriorityQueue(max_size=10, aging_per_s=100.0)  # strong aging for fast test
        low = RequestSpec(request_id="low", prompt="bg", priority=1.0, deadline_ms=10_000.0)
        await q.enqueue(low)
        await asyncio.sleep(0.12)  # aged priority ~ 1 + 12 = 13 > 9!
        high = RequestSpec(request_id="high", prompt="fg", priority=9.0, deadline_ms=10_000.0)
        await q.enqueue(high)

        first = await q.dequeue(timeout_s=0.5)
        second = await q.dequeue(timeout_s=0.5)
        assert first is not None and first.request.request_id == "low"
        assert second is not None and second.request.request_id == "high"

    asyncio.run(_run())
