"""Sliding-window circuit breakers tracking 5xx, timeouts, OOMs, and p99 stalls."""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

from orchestrator.models import CircuitState

TransitionCallback = Callable[[str, CircuitState, CircuitState, str], None]


@dataclass(frozen=True)
class BreakerConfig:
    window_s: float = 30.0
    min_samples: int = 4
    failure_rate_threshold: float = 0.50
    oom_trip_count: int = 1
    p99_stall_ms: float = 8000.0
    p99_stall_trip_count: int = 3
    open_duration_s: float = 10.0
    half_open_probes: int = 2


@dataclass(frozen=True)
class _Outcome:
    ts: float
    ok: bool
    kind: str
    latency_ms: float


class SlidingWindowCircuitBreaker:
    """Thread- and asyncio-safe sliding-window circuit breaker per model."""

    def __init__(
        self,
        model_id: str,
        config: BreakerConfig | None = None,
        on_transition: TransitionCallback | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.model_id = model_id
        self.config = config or BreakerConfig()
        self._on_transition = on_transition
        self._clock = clock
        self._lock = threading.Lock()
        self._state = CircuitState.CLOSED
        self._opened_at = 0.0
        self._outcomes: deque[_Outcome] = deque()
        self._half_open_in_flight = 0
        self._half_open_successes = 0
        self.transitions = 0

    @property
    def state(self) -> CircuitState:
        with self._lock:
            self._maybe_advance_open_locked(self._clock())
            return self._state

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self.config.window_s
        while self._outcomes and self._outcomes[0].ts < cutoff:
            self._outcomes.popleft()

    def _transition_locked(self, new_state: CircuitState, reason: str) -> None:
        old = self._state
        if old == new_state:
            return
        self._state = new_state
        self.transitions += 1
        if new_state == CircuitState.OPEN:
            self._opened_at = self._clock()
            self._half_open_in_flight = 0
            self._half_open_successes = 0
        elif new_state == CircuitState.HALF_OPEN:
            self._half_open_in_flight = 0
            self._half_open_successes = 0
        elif new_state == CircuitState.CLOSED:
            self._outcomes.clear()
            self._half_open_in_flight = 0
            self._half_open_successes = 0
        if self._on_transition:
            try:
                self._on_transition(self.model_id, old, new_state, reason)
            except Exception:
                pass

    def _maybe_advance_open_locked(self, now: float) -> None:
        if self._state == CircuitState.OPEN and (now - self._opened_at) >= self.config.open_duration_s:
            self._transition_locked(CircuitState.HALF_OPEN, "cooldown_elapsed")

    def allow_request(self) -> bool:
        with self._lock:
            now = self._clock()
            self._maybe_advance_open_locked(now)
            if self._state == CircuitState.CLOSED:
                return True
            if self._state == CircuitState.OPEN:
                return False
            # HALF_OPEN: allow bounded probe concurrency
            if self._half_open_in_flight < self.config.half_open_probes:
                self._half_open_in_flight += 1
                return True
            return False

    def retry_after_ms(self) -> int:
        with self._lock:
            if self._state != CircuitState.OPEN:
                return 0
            rem_s = max(0.0, self.config.open_duration_s - (self._clock() - self._opened_at))
            return int(round(rem_s * 1000.0))

    def record_success(self, latency_ms: float = 0.0) -> None:
        with self._lock:
            now = self._clock()
            is_stall = latency_ms >= self.config.p99_stall_ms > 0
            if self._state == CircuitState.HALF_OPEN:
                self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
                if is_stall:
                    self._transition_locked(CircuitState.OPEN, f"half_open_p99_stall({latency_ms:.0f}ms)")
                    return
                self._half_open_successes += 1
                if self._half_open_successes >= self.config.half_open_probes:
                    self._transition_locked(CircuitState.CLOSED, "probes_succeeded")
                return
            self._prune_locked(now)
            self._outcomes.append(_Outcome(now, not is_stall, "p99_stall" if is_stall else "ok", latency_ms))
            self._evaluate_closed_locked()

    def record_failure(self, kind: str = "error_5xx", latency_ms: float = 0.0) -> None:
        with self._lock:
            now = self._clock()
            if self._state == CircuitState.HALF_OPEN:
                self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
                self._transition_locked(CircuitState.OPEN, f"half_open_failure({kind})")
                return
            self._prune_locked(now)
            self._outcomes.append(_Outcome(now, False, kind, latency_ms))
            self._evaluate_closed_locked()

    def _evaluate_closed_locked(self) -> None:
        if self._state != CircuitState.CLOSED or not self._outcomes:
            return
        ooms = sum(1 for o in self._outcomes if o.kind == "oom")
        if ooms >= self.config.oom_trip_count:
            self._transition_locked(CircuitState.OPEN, f"oom_threshold({ooms})")
            return
        stalls = sum(1 for o in self._outcomes if o.kind == "p99_stall")
        if stalls >= self.config.p99_stall_trip_count:
            self._transition_locked(CircuitState.OPEN, f"p99_stall_threshold({stalls})")
            return
        total = len(self._outcomes)
        if total < self.config.min_samples:
            return
        failures = sum(1 for o in self._outcomes if not o.ok)
        rate = failures / total
        if rate >= self.config.failure_rate_threshold:
            self._transition_locked(CircuitState.OPEN, f"failure_rate({rate:.2f},n={total})")

    def snapshot(self) -> dict:
        with self._lock:
            now = self._clock()
            self._maybe_advance_open_locked(now)
            self._prune_locked(now)
            total = len(self._outcomes)
            fails = sum(1 for o in self._outcomes if not o.ok)
            return {
                "model_id": self.model_id,
                "state": self._state.value,
                "window_samples": total,
                "window_failures": fails,
                "transitions": self.transitions,
            }


class CircuitBreakerRegistry:
    """Lazy registry managing one sliding-window breaker per model."""

    def __init__(
        self,
        config: BreakerConfig | None = None,
        on_transition: TransitionCallback | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config or BreakerConfig()
        self._on_transition = on_transition
        self._clock = clock
        self._breakers: dict[str, SlidingWindowCircuitBreaker] = {}
        self._lock = threading.Lock()

    def get(self, model_id: str) -> SlidingWindowCircuitBreaker:
        with self._lock:
            cb = self._breakers.get(model_id)
            if cb is None:
                cb = SlidingWindowCircuitBreaker(
                    model_id,
                    config=self._config,
                    on_transition=self._on_transition,
                    clock=self._clock,
                )
                self._breakers[model_id] = cb
            return cb

    def state(self, model_id: str) -> CircuitState:
        return self.get(model_id).state

    def is_available(self, model_id: str) -> bool:
        return self.state(model_id) != CircuitState.OPEN

    def snapshots(self) -> list[dict]:
        with self._lock:
            items = list(self._breakers.values())
        return [b.snapshot() for b in items]
