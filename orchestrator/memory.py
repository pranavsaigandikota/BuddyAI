"""Tiered Memory & Value-Density Eviction Controller (Swap Path).

Manages two distinct model pools:
- ``pinned_models``: never evicted (e.g., universal/fast resident model, embeddings).
- ``burst_models``: eligible for swap when headroom is needed.

Decouples **weight residency** from **paged KV-block allocations** and **prefix-cache
entries** per model. Eviction strictly follows:
  1. KV prefix reuse
  2. KV host RAM / NVMe offload or preemption
  3. Weight eviction in ascending order of:
       EvictScore(v) = (req_rate(v) * hit_rate(v) * margin(v)) / (tau_load(v) * mem_mb(v))
     respecting dwell timer (T_dwell) and per-device swap cooldown (T_cd).
  4. Abort / degrade (with retry_after_ms) if v_req MB cannot be freed within deadline.
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Callable

from orchestrator.models import (
    EvictionPlan,
    KVBlock,
    MemoryConfig,
    ModelPool,
    ModelSpec,
    PrefixCacheEntry,
    ResidencyRecord,
)


class TieredMemoryController:
    """Thread-safe VRAM/host/NVMe memory manager with value-density eviction."""

    def __init__(
        self,
        specs: dict[str, ModelSpec],
        config: MemoryConfig | None = None,
        *,
        clock_ms: Callable[[], float] | None = None,
        eviction_mode: str = "value_density",  # "value_density" | "lru" (for benchmarking)
    ) -> None:
        self.specs = dict(specs)
        self.config = config or MemoryConfig()
        self._clock_ms = clock_ms or (lambda: time.monotonic() * 1000.0)
        self.eviction_mode = eviction_mode
        self._lock = threading.Lock()

        self.pinned_models: set[str] = {
            mid for mid, sp in self.specs.items() if sp.pool == ModelPool.PINNED
        }
        self.burst_models: set[str] = {
            mid for mid, sp in self.specs.items() if sp.pool == ModelPool.BURST
        }

        self._residency: dict[str, ResidencyRecord] = {
            mid: ResidencyRecord(model_id=mid, pool=sp.pool, mem_mb=float(sp.mem_mb))
            for mid, sp in self.specs.items()
        }
        self._kv_blocks: dict[str, KVBlock] = {}
        self._prefix_cache: dict[tuple[str, str], PrefixCacheEntry] = {}  # (model_id, prefix_hash) -> entry
        self._last_swap_ms: float = -1e12

        # Metrics counters
        self.total_swaps = 0
        self.total_swap_bytes = 0
        self.total_preemptions = 0
        self.total_offloads = 0
        self.total_prefix_hits = 0
        self.total_prefix_misses = 0
        self.dwell_blocks = 0
        self.cooldown_blocks = 0

    def register_model(self, spec: ModelSpec) -> None:
        with self._lock:
            self.specs[spec.id] = spec
            if spec.pool == ModelPool.PINNED:
                self.pinned_models.add(spec.id)
                self.burst_models.discard(spec.id)
            else:
                self.burst_models.add(spec.id)
                self.pinned_models.discard(spec.id)
            if spec.id not in self._residency:
                self._residency[spec.id] = ResidencyRecord(
                    model_id=spec.id, pool=spec.pool, mem_mb=float(spec.mem_mb)
                )

    # ------------------------------------------------------------------ accounting
    def _weight_used_mb_locked(self) -> float:
        return sum(r.mem_mb for r in self._residency.values() if r.resident)

    def _kv_used_mb_locked(self, tier: str = "vram") -> float:
        return sum(b.size_mb for b in self._kv_blocks.values() if b.tier == tier)

    def vram_used_mb(self) -> float:
        with self._lock:
            return self._weight_used_mb_locked() + self._kv_used_mb_locked("vram")

    def vram_free_mb(self) -> float:
        with self._lock:
            return max(0.0, self.config.total_vram_mb - (self._weight_used_mb_locked() + self._kv_used_mb_locked("vram")))

    def kv_utilization(self) -> float:
        with self._lock:
            weight = self._weight_used_mb_locked()
            kv_cap = max(1.0, self.config.total_vram_mb - weight)
            return min(1.0, self._kv_used_mb_locked("vram") / kv_cap)

    def is_resident(self, model_id: str) -> bool:
        with self._lock:
            rec = self._residency.get(model_id)
            return bool(rec and rec.resident)

    def resident_models(self) -> list[str]:
        with self._lock:
            return [mid for mid, r in self._residency.items() if r.resident]

    def residency_snapshot(self, model_id: str) -> ResidencyRecord | None:
        with self._lock:
            rec = self._residency.get(model_id)
            if rec is None:
                return None
            return ResidencyRecord(
                model_id=rec.model_id,
                pool=rec.pool,
                mem_mb=rec.mem_mb,
                resident=rec.resident,
                loaded_at_ms=rec.loaded_at_ms,
                last_used_ms=rec.last_used_ms,
                in_flight=rec.in_flight,
                kv_blocks_vram=sum(1 for b in self._kv_blocks.values() if b.model_id == model_id and b.tier == "vram"),
                kv_blocks_host=sum(1 for b in self._kv_blocks.values() if b.model_id == model_id and b.tier == "host"),
                kv_blocks_nvme=sum(1 for b in self._kv_blocks.values() if b.model_id == model_id and b.tier == "nvme"),
            )

    def mark_resident(self, model_id: str, *, count_swap: bool = True) -> None:
        now = self._clock_ms()
        with self._lock:
            rec = self._residency[model_id]
            was_resident = rec.resident
            rec.resident = True
            rec.loaded_at_ms = now
            rec.last_used_ms = now
            if not was_resident and count_swap:
                self._last_swap_ms = now
                self.total_swaps += 1
                self.total_swap_bytes += int(rec.mem_mb * 1024 * 1024)

    def acquire_in_flight(self, model_id: str) -> None:
        now = self._clock_ms()
        with self._lock:
            rec = self._residency.get(model_id)
            if rec:
                rec.in_flight += 1
                rec.last_used_ms = now

    def release_in_flight(self, model_id: str) -> None:
        now = self._clock_ms()
        with self._lock:
            rec = self._residency.get(model_id)
            if rec:
                rec.in_flight = max(0, rec.in_flight - 1)
                rec.last_used_ms = now

    # ------------------------------------------------------------------ KV / prefix tiering
    def has_prefix(self, model_id: str, prefix_hash: str) -> bool:
        if not prefix_hash:
            return False
        with self._lock:
            entry = self._prefix_cache.get((model_id, prefix_hash))
            return entry is not None and any(bid in self._kv_blocks for bid in entry.block_ids)

    def reuse_prefix(self, model_id: str, prefix_hash: str) -> tuple[bool, list[str], str]:
        """Try to reuse cached KV prefix blocks (bringing host/NVMe blocks back if needed)."""
        if not prefix_hash:
            return False, [], "none"
        now = self._clock_ms()
        with self._lock:
            entry = self._prefix_cache.get((model_id, prefix_hash))
            if entry is None:
                self.total_prefix_misses += 1
                return False, [], "none"
            live_blocks = [self._kv_blocks[bid] for bid in entry.block_ids if bid in self._kv_blocks]
            if not live_blocks:
                self._prefix_cache.pop((model_id, prefix_hash), None)
                self.total_prefix_misses += 1
                return False, [], "none"
            tier = live_blocks[0].tier
            for b in live_blocks:
                b.last_access_ms = now
                if b.tier != "vram":
                    b.tier = "vram"
            entry.tier = "vram"
            entry.hit_count += 1
            entry.last_hit_ms = now
            self.total_prefix_hits += 1
            return True, [b.block_id for b in live_blocks], tier

    def allocate_kv(
        self,
        model_id: str,
        session_id: str,
        prefix_hash: str,
        num_blocks: int = 1,
        *,
        pin_active: bool = True,
    ) -> list[str]:
        """Allocate paged KV blocks for a model/session decoupled from weights."""
        if num_blocks <= 0:
            return []
        now = self._clock_ms()
        with self._lock:
            spec = self.specs.get(model_id)
            block_mb = spec.kv_mb_per_block if spec else self.config.default_kv_block_mb
            created: list[str] = []
            for _ in range(num_blocks):
                bid = f"kv-{model_id}-{uuid.uuid4().hex[:8]}"
                self._kv_blocks[bid] = KVBlock(
                    block_id=bid,
                    model_id=model_id,
                    session_id=session_id,
                    prefix_hash=prefix_hash,
                    size_mb=block_mb,
                    tier="vram",
                    ref_count=1 if pin_active else 0,
                    created_at_ms=now,
                    last_access_ms=now,
                )
                created.append(bid)
            if prefix_hash:
                self._prefix_cache[(model_id, prefix_hash)] = PrefixCacheEntry(
                    prefix_hash=prefix_hash,
                    model_id=model_id,
                    block_ids=list(created),
                    token_count=num_blocks * 256,
                    tier="vram",
                    hit_count=0,
                    last_hit_ms=now,
                )
            return created

    def release_kv(self, block_ids: list[str]) -> None:
        now = self._clock_ms()
        with self._lock:
            for bid in block_ids:
                blk = self._kv_blocks.get(bid)
                if blk:
                    blk.ref_count = max(0, blk.ref_count - 1)
                    blk.last_access_ms = now

    def _free_kv_blocks_locked(
        self,
        needed_mb: float,
        *,
        protect_prefix: str = "",
        plan: EvictionPlan,
    ) -> float:
        """Step 2: Offload cold VRAM KV blocks to host/NVMe, or preempt unpinned blocks."""
        freed = 0.0
        candidates = [
            b for b in self._kv_blocks.values()
            if b.tier == "vram" and b.ref_count == 0 and (not protect_prefix or b.prefix_hash != protect_prefix)
        ]
        # Evict oldest-accessed KV blocks first
        candidates.sort(key=lambda b: b.last_access_ms)

        host_used = self._kv_used_mb_locked("host")
        nvme_used = self._kv_used_mb_locked("nvme")

        for blk in candidates:
            if freed >= needed_mb:
                break
            if host_used + blk.size_mb <= self.config.host_kv_mb:
                blk.tier = "host"
                host_used += blk.size_mb
                freed += blk.size_mb
                self.total_offloads += 1
                self.total_swap_bytes += int(blk.size_mb * 1024 * 1024)
                plan.offloaded_kv_blocks.append(blk.block_id)
                plan.swap_bytes += int(blk.size_mb * 1024 * 1024)
            elif nvme_used + blk.size_mb <= self.config.nvme_kv_mb:
                blk.tier = "nvme"
                nvme_used += blk.size_mb
                freed += blk.size_mb
                self.total_offloads += 1
                self.total_swap_bytes += int(blk.size_mb * 1024 * 1024)
                plan.offloaded_kv_blocks.append(blk.block_id)
                plan.swap_bytes += int(blk.size_mb * 1024 * 1024)
            else:
                # Preempt (drop) block cleanly if host + NVMe tiers are also full
                self._kv_blocks.pop(blk.block_id, None)
                freed += blk.size_mb
                self.total_preemptions += 1
                plan.preempted_kv_blocks.append(blk.block_id)
        return freed

    # ------------------------------------------------------------------ Value-density scoring
    def evict_score(
        self,
        model_id: str,
        *,
        req_rate: float,
        hit_rate: float,
        margin: float,
        tau_load_ms: float,
    ) -> float:
        """Exact value-density score; lower score = evicted FIRST.

        EvictScore(v) = (req_rate(v) * hit_rate(v) * margin(v)) / (tau_load(v) * mem_mb(v))
        """
        sp = self.specs[model_id]
        numerator = max(0.0, req_rate) * max(0.01, hit_rate) * max(0.01, margin)
        denominator = max(1.0, tau_load_ms) * max(1.0, float(sp.mem_mb))
        return numerator / denominator

    def _quality_margin_locked(self, victim_id: str) -> float:
        """Quality margin lost if ``victim_id`` is evicted relative to remaining residents."""
        v_sp = self.specs[victim_id]
        alt_best = 0.0
        for mid, rec in self._residency.items():
            if mid == victim_id or not rec.resident:
                continue
            sp = self.specs[mid]
            if v_sp.capabilities.intersection(sp.capabilities):
                alt_best = max(alt_best, sp.base_quality)
        return max(0.05, v_sp.base_quality - alt_best + 0.05)

    # ------------------------------------------------------------------ Admission / Eviction
    def plan_and_evict(
        self,
        target_model: str,
        *,
        prefix_hash: str = "",
        extra_kv_mb: float = 0.0,
        deadline_ms: float | None = None,
        stats_fn: Callable[[str], tuple[float, float, float]] | None = None,  # -> (req_rate, hit_rate, tau_load_ms)
        force_ignore_hysteresis: bool = False,
    ) -> EvictionPlan:
        """Admit ``target_model`` requiring v_req MB following the strict 4-step swap order.

        1. Check prefix KV reuse.
        2. Offload / preempt cold KV blocks before touching model weights.
        3. Evict eligible ``burst_models`` weights in ascending EvictScore order
           respecting T_dwell and T_cd (never touching ``pinned_models`` or in-flight models).
        4. Abort cleanly with retry_after_ms if v_req MB cannot be freed within deadline.
        """
        t_start = self._clock_ms()
        max_wait = self.config.eviction_deadline_ms if deadline_ms is None else max(0.0, deadline_ms)

        with self._lock:
            if target_model not in self.specs:
                return EvictionPlan(
                    ok=False, target_model=target_model, required_mb=0.0,
                    abort_reason=f"unknown_model:{target_model}", retry_after_ms=500,
                )

            target_rec = self._residency[target_model]
            weight_req = 0.0 if target_rec.resident else target_rec.mem_mb
            v_req = weight_req + max(0.0, extra_kv_mb)
            plan = EvictionPlan(ok=False, target_model=target_model, required_mb=v_req)

            # Step 1: KV prefix reuse check (avoids recomputation / extra KV allocation)
            if prefix_hash:
                entry = self._prefix_cache.get((target_model, prefix_hash))
                if entry is not None:
                    live = [b for b in entry.block_ids if b in self._kv_blocks]
                    if live:
                        plan.reused_prefix_blocks = list(live)

            used = self._weight_used_mb_locked() + self._kv_used_mb_locked("vram")
            free = max(0.0, self.config.total_vram_mb - used)
            needed = max(0.0, v_req - free)
            if needed <= 0.0:
                plan.ok = True
                return plan

            if (self._clock_ms() - t_start) > max_wait:
                plan.abort_reason = "eviction_deadline_exceeded"
                plan.retry_after_ms = 500
                return plan

            # Step 2: KV host/NVMe offload or preemption FIRST (before touching weights!)
            freed_kv = self._free_kv_blocks_locked(needed, protect_prefix=prefix_hash, plan=plan)
            plan.freed_mb += freed_kv
            needed -= freed_kv
            if needed <= 0.0:
                plan.ok = True
                return plan

            # Step 3: Weight eviction (ONLY burst_models, NEVER pinned_models, NEVER in-flight)
            now = self._clock_ms()
            if (
                not force_ignore_hysteresis
                and self.eviction_mode == "value_density"
                and (now - self._last_swap_ms) < self.config.swap_cooldown_ms
            ):
                self.cooldown_blocks += 1
                rem_cd = max(100, int(self.config.swap_cooldown_ms - (now - self._last_swap_ms)))
                plan.abort_reason = "swap_cooldown_active"
                plan.retry_after_ms = rem_cd
                return plan

            victims: list[tuple[float, str]] = []
            min_dwell_wait_ms = 0.0
            for mid in self.burst_models:
                if mid == target_model:
                    continue
                rec = self._residency[mid]
                if not rec.resident or rec.in_flight > 0:
                    continue
                if not force_ignore_hysteresis and self.eviction_mode == "value_density":
                    held_ms = now - rec.loaded_at_ms
                    if held_ms < self.config.dwell_timer_ms:
                        self.dwell_blocks += 1
                        wait_left = self.config.dwell_timer_ms - held_ms
                        min_dwell_wait_ms = wait_left if min_dwell_wait_ms == 0 else min(min_dwell_wait_ms, wait_left)
                        continue
                if self.eviction_mode == "lru":
                    score = rec.last_used_ms
                else:
                    if stats_fn:
                        req_rate, hit_rate, tau_load_ms = stats_fn(mid)
                    else:
                        req_rate, hit_rate, tau_load_ms = 1.0, 0.5, self.specs[mid].tau_load_ms
                    margin = self._quality_margin_locked(mid)
                    score = self.evict_score(
                        mid,
                        req_rate=req_rate,
                        hit_rate=hit_rate,
                        margin=margin,
                        tau_load_ms=tau_load_ms,
                    )
                plan.victim_scores[mid] = score
                victims.append((score, mid))

            victims.sort(key=lambda item: item[0])  # ascending EvictScore (lowest value density first)

            for _score, vid in victims:
                if needed <= 0.0:
                    break
                if (self._clock_ms() - t_start) > max_wait:
                    plan.abort_reason = "eviction_deadline_exceeded"
                    plan.retry_after_ms = 500
                    return plan
                vrec = self._residency[vid]
                # Offload/preempt any remaining non-active KV blocks belonging to the evicted model
                for blk in list(self._kv_blocks.values()):
                    if blk.model_id == vid and blk.tier == "vram" and blk.ref_count == 0:
                        blk.tier = "host" if self._kv_used_mb_locked("host") + blk.size_mb <= self.config.host_kv_mb else "nvme"
                        plan.offloaded_kv_blocks.append(blk.block_id)
                        self.total_offloads += 1
                        plan.freed_mb += blk.size_mb
                        needed -= blk.size_mb
                vrec.resident = False
                plan.evicted_weights.append(vid)
                plan.freed_mb += vrec.mem_mb
                needed -= vrec.mem_mb
                self._last_swap_ms = self._clock_ms()
                self.total_swap_bytes += int(vrec.mem_mb * 1024 * 1024)
                plan.swap_bytes += int(vrec.mem_mb * 1024 * 1024)

            if needed <= 0.0:
                plan.ok = True
                return plan

            # Step 4: Cannot free v_req within deadline/constraints -> abort cleanly
            if min_dwell_wait_ms > 0:
                plan.abort_reason = "dwell_timer_protected"
                plan.retry_after_ms = max(100, int(min_dwell_wait_ms))
            else:
                plan.abort_reason = f"insufficient_vram_short_{needed:.0f}mb"
                plan.retry_after_ms = 1000
            return plan

    def metrics(self) -> dict[str, float | int]:
        with self._lock:
            total_prefix = self.total_prefix_hits + self.total_prefix_misses
            return {
                "vram_used_mb": round(self._weight_used_mb_locked() + self._kv_used_mb_locked("vram"), 1),
                "vram_total_mb": self.config.total_vram_mb,
                "resident_count": sum(1 for r in self._residency.values() if r.resident),
                "total_swaps": self.total_swaps,
                "total_swap_bytes": self.total_swap_bytes,
                "total_preemptions": self.total_preemptions,
                "total_offloads": self.total_offloads,
                "cache_hit_rate": round(self.total_prefix_hits / total_prefix, 4) if total_prefix else 0.0,
                "dwell_blocks": self.dwell_blocks,
                "cooldown_blocks": self.cooldown_blocks,
            }
