"""Single-flight coalescing model loader preventing cold-start thundering herds."""
from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable

from orchestrator.models import DeadlineExceededError

LoadFn = Callable[[str, float], Awaitable[float]]  # (model_id, deadline_s) -> load_ms


class SingleFlightLoader:
    """Guarantees exactly one concurrent load task per model_id.

    Individual caller timeouts abort only the caller's await using ``asyncio.shield``
    so one slow/cancelled caller never kills a load shared by other healthy waiters.
    """

    def __init__(self) -> None:
        self._inflight: dict[str, asyncio.Task[float]] = {}
        self._lock = asyncio.Lock()
        self.load_calls = 0
        self.coalesced_waiters = 0
        self.failed_loads = 0

    async def load(
        self,
        model_id: str,
        load_fn: LoadFn,
        *,
        deadline_ms: float = 30_000.0,
    ) -> tuple[float, bool]:
        """Load ``model_id`` once across concurrent callers.

        Returns ``(load_ms, was_leader)``.
        """
        if deadline_ms <= 0:
            raise DeadlineExceededError(f"No deadline left to load {model_id}")
        deadline_s = deadline_ms / 1000.0

        was_leader = False
        async with self._lock:
            task = self._inflight.get(model_id)
            if task is None or task.done():
                self.load_calls += 1
                was_leader = True
                t0 = time.monotonic()

                async def _run() -> float:
                    try:
                        measured = await load_fn(model_id, max(0.5, deadline_s))
                        if measured and measured > 0:
                            return float(measured)
                        return (time.monotonic() - t0) * 1000.0
                    except BaseException:
                        self.failed_loads += 1
                        raise
                    finally:
                        # Remove completed task so future retries start fresh
                        async with self._lock:
                            if self._inflight.get(model_id) is task:
                                self._inflight.pop(model_id, None)

                task = asyncio.create_task(_run(), name=f"sf-load-{model_id}")
                self._inflight[model_id] = task
            else:
                self.coalesced_waiters += 1

        try:
            load_ms = await asyncio.wait_for(asyncio.shield(task), timeout=deadline_s)
            return load_ms, was_leader
        except asyncio.TimeoutError as exc:
            raise DeadlineExceededError(
                f"Timed out waiting {deadline_ms:.0f}ms for single-flight load of {model_id}"
            ) from exc

    def is_loading(self, model_id: str) -> bool:
        t = self._inflight.get(model_id)
        return t is not None and not t.done()

    def stats(self) -> dict[str, int]:
        return {
            "load_calls": self.load_calls,
            "coalesced_waiters": self.coalesced_waiters,
            "failed_loads": self.failed_loads,
            "in_flight": sum(1 for t in self._inflight.values() if not t.done()),
        }
