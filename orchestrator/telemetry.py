"""Dual-timescale non-blocking telemetry sink and Lagrangian dual-ascent updater."""
from __future__ import annotations

import asyncio
import math
import threading
import time
from collections import deque
from dataclasses import dataclass

from orchestrator.models import LagrangeMultipliers, ModelSpec, SLOTargets, TelemetryEvent


@dataclass
class ModelEWMA:
    q_hat: float
    c_hat: float
    tau_load_ms: float
    req_timestamps: deque[float]
    cache_hits: int = 0
    cache_misses: int = 0

    def req_rate(self, now_s: float, window_s: float = 60.0) -> float:
        cutoff = now_s - window_s
        while self.req_timestamps and self.req_timestamps[0] < cutoff:
            self.req_timestamps.popleft()
        return len(self.req_timestamps) / max(1.0, window_s)

    def hit_rate(self) -> float:
        total = self.cache_hits + self.cache_misses
        return 0.5 if total == 0 else (self.cache_hits / total)


class TelemetryCollector:
    """Non-blocking metrics sink recording routing, cache, load, swap, KV, latency, and breaker events."""

    def __init__(self, models: dict[str, ModelSpec], *, max_queue: int = 4096, window_size: int = 256) -> None:
        self._queue: asyncio.Queue[TelemetryEvent] = asyncio.Queue(maxsize=max_queue)
        self._lock = threading.Lock()
        self._dropped_events = 0
        self._model_ewma: dict[str, ModelEWMA] = {
            mid: ModelEWMA(
                q_hat=sp.base_quality,
                c_hat=sp.base_cost,
                tau_load_ms=sp.tau_load_ms,
                req_timestamps=deque(maxlen=500),
            )
            for mid, sp in models.items()
        }
        # Per (model_id, category) quality estimates
        self._cat_quality: dict[tuple[str, str], float] = {}

        # Rolling metric windows
        self.routing_ms: deque[float] = deque(maxlen=window_size)
        self.cold_load_ms: deque[float] = deque(maxlen=window_size)
        self.ttft_ms: deque[float] = deque(maxlen=window_size)
        self.tpot_ms: deque[float] = deque(maxlen=window_size)
        self.costs: deque[float] = deque(maxlen=window_size)
        self.kv_utilization: deque[float] = deque(maxlen=window_size)
        self.queue_pressures: deque[float] = deque(maxlen=window_size)
        self.swap_flags: deque[int] = deque(maxlen=window_size)
        self.swap_bytes: int = 0
        self.preemptions: int = 0
        self.cache_hits: int = 0
        self.cache_misses: int = 0
        self.escalations: int = 0
        self.requests_total: int = 0
        self.breaker_transitions: int = 0

    def register_model(self, spec: ModelSpec) -> None:
        with self._lock:
            if spec.id not in self._model_ewma:
                self._model_ewma[spec.id] = ModelEWMA(
                    q_hat=spec.base_quality,
                    c_hat=spec.base_cost,
                    tau_load_ms=spec.tau_load_ms,
                    req_timestamps=deque(maxlen=500),
                )

    def emit(self, event: TelemetryEvent) -> None:
        """Non-blocking emit; drops gracefully if queue is saturated (never stalls fast path)."""
        self._ingest(event)
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self._dropped_events += 1

    def drain(self, limit: int = 256) -> list[TelemetryEvent]:
        out: list[TelemetryEvent] = []
        for _ in range(limit):
            try:
                out.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return out

    def _ingest(self, evt: TelemetryEvent) -> None:
        d = evt.data
        now_s = time.monotonic()
        with self._lock:
            ew = self._model_ewma.get(evt.model_id)
            if evt.kind == "route":
                self.routing_ms.append(float(d.get("routing_ms", 0.0)))
                self.queue_pressures.append(float(d.get("queue_pressure", 0.0)))
                if d.get("escalated"):
                    self.escalations += 1
            elif evt.kind == "inference":
                self.requests_total += 1
                self.ttft_ms.append(float(d.get("ttft_ms", 0.0)))
                self.tpot_ms.append(float(d.get("tpot_ms", 0.0)))
                self.costs.append(float(d.get("cost", 0.0)))
                self.swap_flags.append(1 if d.get("cold_loaded") else 0)
                if d.get("cache_hit"):
                    self.cache_hits += 1
                    if ew:
                        ew.cache_hits += 1
                else:
                    self.cache_misses += 1
                    if ew:
                        ew.cache_misses += 1
                if ew:
                    ew.req_timestamps.append(now_s)
            elif evt.kind == "cold_load":
                self.cold_load_ms.append(float(d.get("load_ms", 0.0)))
            elif evt.kind == "swap":
                self.swap_bytes += int(d.get("swap_bytes", 0))
                self.preemptions += int(d.get("preemptions", 0))
            elif evt.kind == "kv_util":
                self.kv_utilization.append(float(d.get("utilization", 0.0)))
            elif evt.kind == "breaker_transition":
                self.breaker_transitions += 1

    # ------------------------------------------------------------------ EWMA updates
    def update_quality(self, model_id: str, category: str, outcome_score: float, *, alpha: float = 0.25) -> None:
        score = max(0.0, min(1.0, float(outcome_score)))
        with self._lock:
            ew = self._model_ewma.get(model_id)
            if ew:
                ew.q_hat = (1.0 - alpha) * ew.q_hat + alpha * score
            key = (model_id, category)
            prev = self._cat_quality.get(key, ew.q_hat if ew else score)
            self._cat_quality[key] = (1.0 - alpha) * prev + alpha * score

    def update_load_time(self, model_id: str, load_ms: float, *, alpha: float = 0.25) -> None:
        if load_ms <= 0:
            return
        with self._lock:
            ew = self._model_ewma.get(model_id)
            if ew:
                ew.tau_load_ms = (1.0 - alpha) * ew.tau_load_ms + alpha * float(load_ms)

    def update_cost(self, model_id: str, cost: float, *, alpha: float = 0.25) -> None:
        if cost < 0:
            return
        with self._lock:
            ew = self._model_ewma.get(model_id)
            if ew:
                ew.c_hat = (1.0 - alpha) * ew.c_hat + alpha * float(cost)

    def q_hat(self, model_id: str, category: str = "chat", fallback: float = 0.7) -> float:
        with self._lock:
            if (model_id, category) in self._cat_quality:
                return self._cat_quality[(model_id, category)]
            ew = self._model_ewma.get(model_id)
            return ew.q_hat if ew else fallback

    def c_hat(self, model_id: str, fallback: float = 0.1) -> float:
        with self._lock:
            ew = self._model_ewma.get(model_id)
            return ew.c_hat if ew else fallback

    def tau_load_ms(self, model_id: str, fallback: float = 2500.0) -> float:
        with self._lock:
            ew = self._model_ewma.get(model_id)
            return ew.tau_load_ms if ew else fallback

    def eviction_stats(self, model_id: str) -> tuple[float, float, float]:
        now_s = time.monotonic()
        with self._lock:
            ew = self._model_ewma.get(model_id)
            if ew is None:
                return (0.01, 0.5, 2500.0)
            return (max(0.01, ew.req_rate(now_s)), ew.hit_rate(), ew.tau_load_ms)

    @staticmethod
    def _percentile(values: deque[float], p: float) -> float:
        if not values:
            return 0.0
        s = sorted(values)
        idx = min(len(s) - 1, max(0, int(math.ceil(p * len(s))) - 1))
        return s[idx]

    def summary(self) -> dict:
        with self._lock:
            total_cache = self.cache_hits + self.cache_misses
            return {
                "requests_total": self.requests_total,
                "routing_ms_avg": round(sum(self.routing_ms) / len(self.routing_ms), 3) if self.routing_ms else 0.0,
                "cache_hit_rate": round(self.cache_hits / total_cache, 4) if total_cache else 0.0,
                "cold_load_ms_avg": round(sum(self.cold_load_ms) / len(self.cold_load_ms), 1) if self.cold_load_ms else 0.0,
                "swap_bytes": self.swap_bytes,
                "swap_rate": round(sum(self.swap_flags) / len(self.swap_flags), 4) if self.swap_flags else 0.0,
                "kv_utilization_avg": round(sum(self.kv_utilization) / len(self.kv_utilization), 4) if self.kv_utilization else 0.0,
                "preemptions": self.preemptions,
                "ttft_p50_ms": round(self._percentile(self.ttft_ms, 0.50), 1),
                "ttft_p95_ms": round(self._percentile(self.ttft_ms, 0.95), 1),
                "ttft_p99_ms": round(self._percentile(self.ttft_ms, 0.99), 1),
                "tpot_avg_ms": round(sum(self.tpot_ms) / len(self.tpot_ms), 1) if self.tpot_ms else 0.0,
                "cost_avg": round(sum(self.costs) / len(self.costs), 4) if self.costs else 0.0,
                "queue_pressure_avg": round(sum(self.queue_pressures) / len(self.queue_pressures), 4) if self.queue_pressures else 0.0,
                "escalation_rate": round(self.escalations / max(1, self.requests_total), 4),
                "breaker_transitions": self.breaker_transitions,
                "dropped_events": self._dropped_events,
            }


class DualAscentUpdater:
    """Slow-path background updater adjusting Lagrangian multipliers via projected gradient ascent."""

    def __init__(
        self,
        telemetry: TelemetryCollector,
        multipliers: LagrangeMultipliers,
        targets: SLOTargets | None = None,
        *,
        interval_s: float = 2.0,
    ) -> None:
        self.telemetry = telemetry
        self.multipliers = multipliers
        self.targets = targets or SLOTargets()
        self.interval_s = interval_s
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self.updates = 0

    def step(self) -> dict[str, float]:
        """Execute one clamped projected gradient ascent step against SLO targets."""
        snap = self.telemetry.summary()
        t = self.targets
        if snap["requests_total"] == 0:
            return self.multipliers.snapshot()

        # Cost constraint violation: avg_cost - target_cost
        g_cost = (snap["cost_avg"] - t.target_cost) / max(0.05, t.target_cost)
        # Latency constraint violation: (p95_ttft - target_ttft) / target_ttft
        g_lat = (snap["ttft_p95_ms"] - t.target_ttft_ms) / max(100.0, t.target_ttft_ms)
        # Swap-rate constraint violation
        g_swap = (snap["swap_rate"] - t.target_swap_rate) / max(0.05, t.target_swap_rate)
        # Queue-pressure constraint violation
        g_queue = (snap["queue_pressure_avg"] - t.target_queue_pressure) / max(0.05, t.target_queue_pressure)

        self.multipliers.lambda_c += t.eta_c * g_cost
        self.multipliers.lambda_l += t.eta_l * g_lat
        self.multipliers.lambda_s += t.eta_s * g_swap
        self.multipliers.lambda_p += t.eta_p * g_queue
        self.multipliers.clamp()
        self.updates += 1
        return self.multipliers.snapshot()

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="dual-ascent-updater")

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=2.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_s)
                break
            except asyncio.TimeoutError:
                self.telemetry.drain(limit=512)
                self.step()
