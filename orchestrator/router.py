"""Constrained Utility Router (Fast Path) with Lagrangian scoring and warm-effort check."""
from __future__ import annotations

import time

from orchestrator.circuit_breaker import CircuitBreakerRegistry
from orchestrator.memory import TieredMemoryController
from orchestrator.models import (
    CandidateScore,
    Capability,
    LagrangeMultipliers,
    ModelSpec,
    ReasoningEffort,
    RequestSpec,
    RoutingDecision,
)
from orchestrator.telemetry import TelemetryCollector


class ConstrainedUtilityRouter:
    """Filters feasible models and scores them with Lagrangian dual utility.

    U(m | r) = q_hat(m, r)
             - lambda_c * c_hat(m, r)
             - lambda_l * l_eff(m, r)
             - lambda_s * I(not resident(m)) * (tau_load(m) / slo_ttft_ms)
             - lambda_p * queue_pressure(m)

    Before admitting a cold model swap, checks whether increasing reasoning effort
    on a warm resident model yields higher net utility.
    """

    def __init__(
        self,
        models: dict[str, ModelSpec],
        memory: TieredMemoryController,
        breakers: CircuitBreakerRegistry,
        telemetry: TelemetryCollector,
        multipliers: LagrangeMultipliers,
        *,
        prefix_discount: float = 0.45,
        queue_service_ms: float = 350.0,
        queue_capacity: int = 8,
    ) -> None:
        self.models = models
        self.memory = memory
        self.breakers = breakers
        self.telemetry = telemetry
        self.multipliers = multipliers
        self.prefix_discount = prefix_discount
        self.queue_service_ms = queue_service_ms
        self.queue_capacity = max(1, queue_capacity)
        self._queue_depth: dict[str, int] = {}

    def set_queue_depth(self, model_id: str, depth: int) -> None:
        self._queue_depth[model_id] = max(0, int(depth))

    def queue_depth(self, model_id: str) -> int:
        return self._queue_depth.get(model_id, 0)

    def queue_pressure(self, model_id: str) -> float:
        return min(1.0, self.queue_depth(model_id) / self.queue_capacity)

    def filter_feasible(self, req: RequestSpec) -> list[ModelSpec]:
        req_caps = set(req.required_capabilities)
        if req.force_think and Capability.CHAT in req_caps:
            # Prefer reasoning-capable models if any exist; keep feasible fallback if none do.
            pass
        feasible: list[ModelSpec] = []
        for sp in self.models.values():
            if sp.context_limit < req.estimated_tokens:
                continue
            if not sp.has_capabilities(req_caps):
                continue
            if req.policy_tags and not sp.matches_policy(req.policy_tags):
                continue
            if not self.breakers.is_available(sp.id):
                continue
            feasible.append(sp)
        return feasible

    def effective_latency(
        self,
        spec: ModelSpec,
        req: RequestSpec,
        effort: ReasoningEffort,
        *,
        prefix_hit: bool,
    ) -> float:
        """Normalized effective latency l_eff(m, r) accounting for KV affinity + batch queue depth."""
        discount = self.prefix_discount if prefix_hit else 0.0
        effort_mult = spec.effort_latency_mult.get(effort, 1.0)
        q_wait_ms = self.queue_depth(spec.id) * self.queue_service_ms
        raw_ms = spec.base_ttft_ms * (1.0 - discount) * effort_mult + q_wait_ms
        return raw_ms / max(50.0, req.slo_ttft_ms)

    def score_candidate(
        self,
        spec: ModelSpec,
        req: RequestSpec,
        effort: ReasoningEffort,
    ) -> CandidateScore:
        resident = self.memory.is_resident(spec.id)
        prefix_hit = self.memory.has_prefix(spec.id, req.prefix_hash)
        q_base = self.telemetry.q_hat(spec.id, req.task_category, fallback=spec.base_quality)
        c_base = self.telemetry.c_hat(spec.id, fallback=spec.base_cost)
        tau_ms = self.telemetry.tau_load_ms(spec.id, fallback=spec.tau_load_ms)

        q_hat = min(1.0, q_base + spec.effort_quality_gain.get(effort, 0.0))
        if req.force_think and Capability.REASONING in spec.capabilities:
            q_hat = min(1.0, q_hat + 0.10)
        c_hat = c_base * spec.effort_cost_mult.get(effort, 1.0)
        l_eff = self.effective_latency(spec, req, effort, prefix_hit=prefix_hit)
        swap_penalty = 0.0 if resident else (tau_ms / max(50.0, req.slo_ttft_ms))
        qp = self.queue_pressure(spec.id)

        lam = self.multipliers
        utility = (
            q_hat
            - lam.lambda_c * c_hat
            - lam.lambda_l * l_eff
            - lam.lambda_s * swap_penalty
            - lam.lambda_p * qp
        )
        return CandidateScore(
            model_id=spec.id,
            effort=effort,
            utility=round(utility, 6),
            q_hat=round(q_hat, 4),
            c_hat=round(c_hat, 4),
            l_eff=round(l_eff, 4),
            swap_penalty=round(swap_penalty, 4),
            queue_pressure=round(qp, 4),
            resident=resident,
            prefix_hit=prefix_hit,
        )

    def route(self, req: RequestSpec) -> RoutingDecision:
        t0 = time.perf_counter()
        feasible = self.filter_feasible(req)
        if not feasible:
            routing_ms = (time.perf_counter() - t0) * 1000.0
            return RoutingDecision(
                selected_model="",
                effort=req.reasoning_effort,
                cold_swap_needed=False,
                used_warm_effort_escalation=False,
                fallback_chain=[],
                scores=[],
                routing_ms=routing_ms,
                reason="no_feasible_models",
            )

        base_effort = ReasoningEffort.HIGH if req.force_think else req.reasoning_effort
        scored: list[CandidateScore] = [
            self.score_candidate(sp, req, base_effort) for sp in feasible
        ]
        scored.sort(key=lambda s: s.utility, reverse=True)
        best = scored[0]
        used_warm_escalation = False
        reason = "utility_max"

        # Explicit preferred model override (if feasible and not OPEN)
        if req.metadata.get("preferred_model"):
            pref = str(req.metadata["preferred_model"])
            pref_hit = next((s for s in scored if s.model_id == pref), None)
            if pref_hit is not None:
                best = pref_hit
                reason = "preferred_model"

        # Before admitting a cold model swap, check whether increasing reasoning effort
        # on any warm resident model yields >= net utility!
        if not best.resident and reason == "utility_max":
            warm_candidates = [sp for sp in feasible if self.memory.is_resident(sp.id) and sp.supports_reasoning_effort]
            best_warm: CandidateScore | None = None
            for sp in warm_candidates:
                for lvl in ReasoningEffort.higher_levels(base_effort):
                    cand = self.score_candidate(sp, req, lvl)
                    cand.note = "warm_effort_escalation"
                    if best_warm is None or cand.utility > best_warm.utility:
                        best_warm = cand
            if best_warm is not None and best_warm.utility >= best.utility:
                best = best_warm
                used_warm_escalation = True
                reason = "warm_effort_beats_cold_swap"
                scored.append(best_warm)
                scored.sort(key=lambda s: s.utility, reverse=True)

        # Deduplicated ordered fallback chain
        fallbacks: list[str] = []
        for s in scored:
            if s.model_id != best.model_id and s.model_id not in fallbacks:
                fallbacks.append(s.model_id)

        routing_ms = (time.perf_counter() - t0) * 1000.0
        return RoutingDecision(
            selected_model=best.model_id,
            effort=best.effort,
            cold_swap_needed=not best.resident,
            used_warm_effort_escalation=used_warm_escalation,
            fallback_chain=fallbacks,
            scores=scored,
            routing_ms=round(routing_ms, 3),
            reason=reason,
        )
