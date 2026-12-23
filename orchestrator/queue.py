"""Priority request queue with aging (anti-starvation) and strict deadline tracking."""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from orchestrator.models import DeadlineExceededError, RequestSpec


@dataclass
class QueuedItem:
    request: RequestSpec
    future: asyncio.Future
    enqueued_at_ms: float = field(default_factory=lambda: time.monotonic() * 1000.0)
    seq: int = 0

    def effective_priority(self, now_ms: float, aging_per_s: float) -> float:
        wait_s = max(0.0, (now_ms - self.enqueued_at_ms) / 1000.0)
        return self.request.priority + aging_per_s * wait_s


class AgingPriorityQueue:
    """Async priority queue that ages waiting items so low-priority work cannot starve."""

    def __init__(
        self,
        *,
        max_size: int = 256,
        aging_per_s: float = 2.0,
    ) -> None:
        self.max_size = max_size
        self.aging_per_s = aging_per_s
        self._items: list[QueuedItem] = []
        self._seq = 0
        self._cond = asyncio.Condition()
        self._dropped_expired = 0

    async def enqueue(self, request: RequestSpec) -> QueuedItem:
        if request.is_expired():
            self._dropped_expired += 1
            raise DeadlineExceededError(f"Request {request.request_id} expired before enqueue")
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        async with self._cond:
            if len(self._items) >= self.max_size:
                # Evict any expired entries first
                now_ms = time.monotonic() * 1000.0
                self._prune_expired_locked(now_ms)
            if len(self._items) >= self.max_size:
                raise asyncio.QueueFull(f"Orchestrator queue full ({self.max_size})")
            self._seq += 1
            item = QueuedItem(request=request, future=fut, seq=self._seq)
            self._items.append(item)
            self._cond.notify(1)
            return item

    def _prune_expired_locked(self, now_ms: float) -> None:
        keep: list[QueuedItem] = []
        for item in self._items:
            if item.request.is_expired(now_ms):
                self._dropped_expired += 1
                if not item.future.done():
                    item.future.set_exception(
                        DeadlineExceededError(f"Request {item.request.request_id} expired in queue")
                    )
            else:
                keep.append(item)
        self._items = keep

    async def dequeue(self, timeout_s: float | None = None) -> QueuedItem | None:
        async with self._cond:
            while True:
                now_ms = time.monotonic() * 1000.0
                self._prune_expired_locked(now_ms)
                if self._items:
                    # Pick highest effective priority (FIFO tie-breaker on seq)
                    best_idx = 0
                    best_key = (
                        self._items[0].effective_priority(now_ms, self.aging_per_s),
                        -self._items[0].seq,
                    )
                    for i in range(1, len(self._items)):
                        key = (
                            self._items[i].effective_priority(now_ms, self.aging_per_s),
                            -self._items[i].seq,
                        )
                        if key > best_key:
                            best_key = key
                            best_idx = i
                    return self._items.pop(best_idx)
                try:
                    await asyncio.wait_for(self._cond.wait(), timeout=timeout_s)
                except asyncio.TimeoutError:
                    return None

    def depth(self) -> int:
        return len(self._items)

    @property
    def pressure(self) -> float:
        return min(1.0, len(self._items) / max(1, self.max_size))

    @property
    def dropped_expired(self) -> int:
        return self._dropped_expired
