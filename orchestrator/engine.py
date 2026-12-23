"""Unified Multi-Model Orchestration & Tiered Memory Management Engine."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from orchestrator.adapters import InferenceAdapter, OllamaAdapter
from orchestrator.circuit_breaker import BreakerConfig, CircuitBreakerRegistry
from orchestrator.loader import SingleFlightLoader
from orchestrator.memory import TieredMemoryController
from orchestrator.models import (
    AdapterError,
    Capability,
    CapacityDegradedError,
    CircuitState,
    DeadlineExceededError,
    InferenceResponse,
    LagrangeMultipliers,
    MemoryConfig,
    ModelPool,
    ModelSpec,
    ReasoningEffort,
    RequestSpec,
    SLOTargets,
    TelemetryEvent,
)
from orchestrator.queue import AgingPriorityQueue
from orchestrator.router import ConstrainedUtilityRouter
from orchestrator.telemetry import DualAscentUpdater, TelemetryCollector

log = logging.getLogger("jarvis.orchestrator")


class OrchestratorEngine:
    """Coordinates routing, single-flight loading, tiered eviction, breakers, queue, and dual ascent."""

    def __init__(
        self,
        models: dict[str, ModelSpec],
        adapters: dict[str, InferenceAdapter],
        *,
        memory_config: MemoryConfig | None = None,
        breaker_config: BreakerConfig | None = None,
        slo_targets: SLOTargets | None = None,
        multipliers: LagrangeMultipliers | None = None,
        queue_max_size: int = 256,
        aging_per_s: float = 2.0,
        dual_ascent_interval_s: float = 5.0,
        eviction_mode: str = "value_density",
        clock_ms=None,
    ) -> None:
        self.models = dict(models)
        self.adapters = dict(adapters)
        self.multipliers = multipliers or LagrangeMultipliers()
        self.telemetry = TelemetryCollector(self.models)
        self.memory = TieredMemoryController(
            self.models,
            config=memory_config or MemoryConfig(),
            clock_ms=clock_ms,
            eviction_mode=eviction_mode,
        )
        self.breakers = CircuitBreakerRegistry(
            config=breaker_config or BreakerConfig(),
            on_transition=self._on_breaker_transition,
        )
        self.loader = SingleFlightLoader()
        self.queue = AgingPriorityQueue(max_size=queue_max_size, aging_per_s=aging_per_s)
        self.router = ConstrainedUtilityRouter(
            self.models,
            self.memory,
            self.breakers,
            self.telemetry,
            self.multipliers,
        )
        self.updater = DualAscentUpdater(
            self.telemetry,
            self.multipliers,
            targets=slo_targets or SLOTargets(),
            interval_s=dual_ascent_interval_s,
        )
        self._workers: list[asyncio.Task] = []
        self._running = False

    def _on_breaker_transition(
        self, model_id: str, old: CircuitState, new: CircuitState, reason: str
    ) -> None:
        log.warning("circuit breaker %s: %s -> %s (%s)", model_id, old.value, new.value, reason)
        self.telemetry.emit(
            TelemetryEvent(
                kind="breaker_transition",
                model_id=model_id,
                data={"from": old.value, "to": new.value, "reason": reason},
            )
        )

    def _adapter_for(self, spec: ModelSpec) -> InferenceAdapter:
        adapter = self.adapters.get(spec.provider) or self.adapters.get("default")
        if adapter is None:
            raise AdapterError(f"No inference adapter registered for provider {spec.provider!r}", kind="error_4xx")
        return adapter

    async def start(self, num_workers: int = 2) -> None:
        if self._running:
            return
        self._running = True
        self.updater.start()
        for i in range(max(1, num_workers)):
            self._workers.append(asyncio.create_task(self._worker_loop(), name=f"orch-worker-{i}"))

    async def stop(self) -> None:
        self._running = False
        await self.updater.stop()
        for w in self._workers:
            w.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    async def _worker_loop(self) -> None:
        while self._running:
            item = await self.queue.dequeue(timeout_s=0.25)
            if item is None:
                continue
            if item.future.done():
                continue
            try:
                res = await self.execute(item.request)
                if not item.future.done():
                    item.future.set_result(res)
            except BaseException as exc:
                if not item.future.done():
                    item.future.set_exception(exc)

    async def submit(self, request: RequestSpec) -> InferenceResponse:
        """Enqueue a request onto the aging priority queue and await its completion."""
        if not self._running:
            return await self.execute(request)
        item = await self.queue.enqueue(request)
        rem_s = request.remaining_deadline_ms() / 1000.0
        if rem_s <= 0:
            raise DeadlineExceededError(f"Request {request.request_id} expired before execution")
        try:
            return await asyncio.wait_for(item.future, timeout=rem_s)
        except asyncio.TimeoutError as exc:
            raise DeadlineExceededError(
                f"Request {request.request_id} exceeded deadline ({request.deadline_ms:.0f}ms)"
            ) from exc

    async def _ensure_resident(
        self,
        spec: ModelSpec,
        request: RequestSpec,
        deadline_ms: float,
    ) -> tuple[bool, float]:
        """Ensure ``spec`` weights are resident using eviction + single-flight load."""
        if self.memory.is_resident(spec.id):
            return False, 0.0
        if deadline_ms <= 0:
            raise DeadlineExceededError(f"No budget left to admit {spec.id}")

        # Evict KV first, then burst weights in ascending EvictScore order
        plan = self.memory.plan_and_evict(
            spec.id,
            prefix_hash=request.prefix_hash,
            extra_kv_mb=spec.kv_mb_per_block,
            deadline_ms=min(deadline_ms, self.memory.config.eviction_deadline_ms),
            stats_fn=self.telemetry.eviction_stats,
        )
        if plan.offloaded_kv_blocks:
            adapter = self._adapter_for(spec)
            await adapter.offload_kv(spec.id, plan.offloaded_kv_blocks)
        if plan.swap_bytes or plan.preempted_kv_blocks:
            self.telemetry.emit(
                TelemetryEvent(
                    kind="swap",
                    model_id=spec.id,
                    data={
                        "swap_bytes": plan.swap_bytes,
                        "preemptions": len(plan.preempted_kv_blocks),
                        "evicted": plan.evicted_weights,
                        "offloaded_kv": len(plan.offloaded_kv_blocks),
                    },
                )
            )
        if not plan.ok:
            raise CapacityDegradedError(
                f"Cannot admit {spec.id}: {plan.abort_reason}",
                retry_after_ms=plan.retry_after_ms or 500,
            )

        for vid in plan.evicted_weights:
            vspec = self.models.get(vid)
            if vspec:
                await self._adapter_for(vspec).unload(vid)

        adapter = self._adapter_for(spec)
        load_ms, was_leader = await self.loader.load(
            spec.id,
            adapter.load,
            deadline_ms=deadline_ms,
        )
        self.memory.mark_resident(spec.id, count_swap=was_leader)
        if was_leader:
            self.telemetry.update_load_time(spec.id, load_ms)
            self.telemetry.emit(
                TelemetryEvent(kind="cold_load", model_id=spec.id, data={"load_ms": load_ms})
            )
        return was_leader, load_ms

    async def execute(self, request: RequestSpec) -> InferenceResponse:
        """Route, admit, execute, and fall back across candidates within strict deadline."""
        decision = self.router.route(request)
        self.telemetry.emit(
            TelemetryEvent(
                kind="route",
                model_id=decision.selected_model,
                category=request.task_category,
                data={
                    "routing_ms": decision.routing_ms,
                    "queue_pressure": self.queue.pressure,
                    "escalated": decision.used_warm_effort_escalation,
                    "reason": decision.reason,
                },
            )
        )
        if not decision.selected_model:
            retry_ms = max(
                (self.breakers.get(mid).retry_after_ms() for mid in self.models),
                default=1000,
            )
            raise CapacityDegradedError(
                "No feasible healthy model matches request requirements.",
                retry_after_ms=max(250, retry_ms),
            )

        candidates = [decision.selected_model, *decision.fallback_chain]
        last_err: Exception | None = None
        last_retry_ms = 500
        hysteresis_blocked = False

        for hop_idx, model_id in enumerate(candidates):
            rem_ms = request.remaining_deadline_ms()
            if rem_ms <= 0:
                raise DeadlineExceededError(
                    f"Request {request.request_id} exhausted deadline before hop {hop_idx} ({model_id})"
                )

            spec = self.models[model_id]
            cb = self.breakers.get(model_id)
            if not cb.allow_request():
                last_retry_ms = max(last_retry_ms, cb.retry_after_ms())
                continue

            effort = decision.effort if hop_idx == 0 else request.reasoning_effort
            allocated_blocks: list[str] = []
            cold_loaded = False
            load_ms = 0.0

            try:
                cold_loaded, load_ms = await self._ensure_resident(spec, request, rem_ms)
                self.memory.acquire_in_flight(model_id)
                self.router.set_queue_depth(model_id, self.router.queue_depth(model_id) + 1)

                # Step 1: Try KV prefix reuse before allocating fresh blocks
                cache_hit, hit_blocks, _tier = self.memory.reuse_prefix(model_id, request.prefix_hash)
                if not cache_hit and request.estimated_tokens > 0:
                    num_blocks = max(1, min(4, request.estimated_tokens // 512))
                    allocated_blocks = self.memory.allocate_kv(
                        model_id, request.session_id, request.prefix_hash, num_blocks=num_blocks
                    )

                call_rem_s = max(0.05, request.remaining_deadline_ms() / 1000.0)
                resp = await self._adapter_for(spec).generate(spec, request, effort, call_rem_s)
                resp.cache_hit = cache_hit or resp.cache_hit
                resp.cold_loaded = cold_loaded or resp.cold_loaded
                resp.load_ms = max(resp.load_ms, load_ms)
                resp.escalated = decision.used_warm_effort_escalation or (hop_idx > 0)

                cb.record_success(resp.ttft_ms)
                self.telemetry.emit(
                    TelemetryEvent(
                        kind="inference",
                        model_id=model_id,
                        category=request.task_category,
                        data={
                            "ttft_ms": resp.ttft_ms,
                            "tpot_ms": resp.tpot_ms,
                            "cost": resp.cost,
                            "cache_hit": resp.cache_hit,
                            "cold_loaded": resp.cold_loaded,
                        },
                    )
                )
                self.telemetry.emit(
                    TelemetryEvent(kind="kv_util", model_id=model_id, data={"utilization": self.memory.kv_utilization()})
                )
                if resp.verifier_score is not None:
                    self.telemetry.update_quality(model_id, request.task_category, resp.verifier_score)
                self.telemetry.update_cost(model_id, resp.cost)
                return resp

            except CapacityDegradedError as exc:
                last_err = exc
                last_retry_ms = max(last_retry_ms, exc.retry_after_ms)
                if "dwell_timer_protected" in str(exc) or "swap_cooldown_active" in str(exc):
                    hysteresis_blocked = True
                continue
            except DeadlineExceededError as exc:
                last_err = exc
                cb.record_failure("timeout", latency_ms=rem_ms)
                continue
            except AdapterError as exc:
                last_err = exc
                if exc.retry_after_ms:
                    last_retry_ms = max(last_retry_ms, exc.retry_after_ms)
                if exc.trips_breaker:
                    cb.record_failure(exc.kind, latency_ms=rem_ms)
                continue
            except Exception as exc:
                last_err = exc
                cb.record_failure("error_5xx", latency_ms=rem_ms)
                continue
            finally:
                if allocated_blocks:
                    self.memory.release_kv(allocated_blocks)
                if self.memory.is_resident(model_id):
                    self.memory.release_in_flight(model_id)
                self.router.set_queue_depth(model_id, max(0, self.router.queue_depth(model_id) - 1))

        # Graceful degradation: when hysteresis (T_dwell / T_cd) blocks a cold swap,
        # serve immediately on the best warm resident model at HIGH reasoning effort
        # instead of failing the user with 503 (unless caller forbids degradation).
        if hysteresis_blocked and not request.metadata.get("strict_capabilities"):
            warm_ids = [
                mid for mid in self.memory.resident_models()
                if self.breakers.is_available(mid)
                and self.models[mid].context_limit >= request.estimated_tokens
                and (not request.policy_tags or self.models[mid].matches_policy(request.policy_tags))
            ]
            if warm_ids:
                warm_ids.sort(key=lambda mid: self.models[mid].base_quality, reverse=True)
                wmid = warm_ids[0]
                wspec = self.models[wmid]
                wcb = self.breakers.get(wmid)
                rem_s = max(0.05, request.remaining_deadline_ms() / 1000.0)
                if wcb.allow_request():
                    try:
                        self.memory.acquire_in_flight(wmid)
                        resp = await self._adapter_for(wspec).generate(wspec, request, ReasoningEffort.HIGH, rem_s)
                        resp.escalated = True
                        resp.cold_loaded = False
                        resp.metadata["degraded_from_hysteresis"] = True
                        wcb.record_success(resp.ttft_ms)
                        self.telemetry.emit(
                            TelemetryEvent(
                                kind="inference",
                                model_id=wmid,
                                category=request.task_category,
                                data={
                                    "ttft_ms": resp.ttft_ms,
                                    "tpot_ms": resp.tpot_ms,
                                    "cost": resp.cost,
                                    "cache_hit": resp.cache_hit,
                                    "cold_loaded": False,
                                },
                            )
                        )
                        return resp
                    finally:
                        self.memory.release_in_flight(wmid)

        if isinstance(last_err, DeadlineExceededError):
            raise last_err
        raise CapacityDegradedError(
            f"All candidate models failed or degraded (last error: {last_err})",
            retry_after_ms=last_retry_ms,
        )

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "multipliers": self.multipliers.snapshot(),
            "telemetry": self.telemetry.summary(),
            "memory": self.memory.metrics(),
            "loader": self.loader.stats(),
            "queue_depth": self.queue.depth(),
            "breakers": self.breakers.snapshots(),
        }


def create_buddy_orchestrator(host: str = "http://127.0.0.1:11434") -> OrchestratorEngine:
    """Build an OrchestratorEngine pre-tuned to this PC's specs and installed Ollama models."""
    import auto_runtime
    import hw_setup

    specs = hw_setup.detect_specs()
    prof = auto_runtime.build_runtime_profile(specs)
    vram_mb = int(max(1024, (specs.vram_gb if specs.vram_gb >= 2.0 else 4.0) * 1024))
    adapter = OllamaAdapter(host=host, num_ctx=prof.num_ctx)

    models: dict[str, ModelSpec] = {
        prof.universal_default: ModelSpec(
            id=prof.universal_default,
            pool=ModelPool.PINNED if specs.vram_gb < 2.0 else ModelPool.BURST,
            mem_mb=650,
            context_limit=prof.num_ctx,
            capabilities=frozenset({Capability.CHAT, Capability.TOOL_USE}),
            base_quality=0.58,
            base_cost=0.04,
            base_ttft_ms=140.0,
            base_tpot_ms=12.0,
            tau_load_ms=1500.0,
            provider="ollama",
        ),
        prof.recommended_chat: ModelSpec(
            id=prof.recommended_chat,
            pool=ModelPool.PINNED,
            mem_mb=int(hw_setup.estimated_model_vram_gb(prof.recommended_chat) * 1024),
            context_limit=prof.num_ctx,
            capabilities=frozenset({Capability.CHAT, Capability.TOOL_USE, Capability.JSON_SCHEMA}),
            base_quality=0.76,
            base_cost=0.10,
            base_ttft_ms=210.0,
            base_tpot_ms=24.0,
            tau_load_ms=2800.0,
            provider="ollama",
        ),
        prof.recommended_reasoning: ModelSpec(
            id=prof.recommended_reasoning,
            pool=ModelPool.BURST,
            mem_mb=int(hw_setup.estimated_model_vram_gb(prof.recommended_reasoning) * 1024),
            context_limit=prof.num_ctx,
            capabilities=frozenset({Capability.CHAT, Capability.REASONING, Capability.TOOL_USE, Capability.JSON_SCHEMA}),
            base_quality=0.88,
            base_cost=0.28,
            base_ttft_ms=420.0,
            base_tpot_ms=38.0,
            tau_load_ms=4800.0,
            provider="ollama",
        ),
        prof.recommended_coding: ModelSpec(
            id=prof.recommended_coding,
            pool=ModelPool.BURST,
            mem_mb=int(hw_setup.estimated_model_vram_gb(prof.recommended_coding) * 1024),
            context_limit=prof.num_ctx,
            capabilities=frozenset({Capability.CHAT, Capability.CODING, Capability.TOOL_USE, Capability.JSON_SCHEMA}),
            base_quality=0.86,
            base_cost=0.20,
            base_ttft_ms=260.0,
            base_tpot_ms=28.0,
            tau_load_ms=3600.0,
            provider="ollama",
        ),
    }

    return OrchestratorEngine(
        models=models,
        adapters={"ollama": adapter, "default": adapter},
        memory_config=MemoryConfig(
            total_vram_mb=vram_mb,
            host_kv_mb=2048,
            nvme_kv_mb=8192,
            dwell_timer_ms=15_000.0,
            swap_cooldown_ms=5_000.0,
        ),
        slo_targets=SLOTargets(target_ttft_ms=1200.0, target_cost=0.20, target_swap_rate=0.10),
    )
