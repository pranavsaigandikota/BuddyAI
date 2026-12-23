"""Core data models, configuration, and errors for the Multi-Model Orchestrator."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ModelPool(str, Enum):
    PINNED = "pinned"
    BURST = "burst"


class CircuitState(str, Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class ReasoningEffort(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"

    def rank(self) -> int:
        return {ReasoningEffort.LOW: 0, ReasoningEffort.MEDIUM: 1, ReasoningEffort.HIGH: 2}[self]

    @classmethod
    def higher_levels(cls, current: "ReasoningEffort") -> list["ReasoningEffort"]:
        r = current.rank()
        return [lvl for lvl in (cls.LOW, cls.MEDIUM, cls.HIGH) if lvl.rank() > r]


class Capability(str, Enum):
    CHAT = "chat"
    TOOL_USE = "tool_use"
    CODING = "coding"
    REASONING = "reasoning"
    VISION = "vision"
    JSON_SCHEMA = "json_schema"


class OrchestratorError(RuntimeError):
    """Base error for orchestrator failures."""


class DeadlineExceededError(OrchestratorError):
    """Raised when a request exhausts its end-to-end deadline budget."""


class CapacityDegradedError(OrchestratorError):
    """Raised when no candidate can be admitted/evicted within deadline (HTTP 503)."""

    def __init__(self, message: str, *, retry_after_ms: int = 1000) -> None:
        super().__init__(message)
        self.retry_after_ms = max(100, int(retry_after_ms))


class AdapterError(OrchestratorError):
    """Typed inference backend error used by circuit breakers and fallback routing."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        kind: str = "error",
        retry_after_ms: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.kind = kind  # "error_5xx" | "timeout" | "oom" | "error_4xx" | "model_missing" | "connect"
        self.retry_after_ms = retry_after_ms

    @property
    def trips_breaker(self) -> bool:
        return self.kind in ("error_5xx", "timeout", "oom", "connect")

    @property
    def retryable(self) -> bool:
        return self.kind in ("error_5xx", "timeout", "oom", "connect", "rate_limit")


@dataclass(frozen=True)
class ModelSpec:
    id: str
    pool: ModelPool = ModelPool.BURST
    mem_mb: int = 1900
    kv_mb_per_block: float = 16.0
    context_limit: int = 4096
    capabilities: frozenset[Capability] = field(
        default_factory=lambda: frozenset({Capability.CHAT, Capability.TOOL_USE})
    )
    policy_tags: frozenset[str] = field(default_factory=lambda: frozenset({"local"}))
    base_quality: float = 0.70          # [0, 1] quality prior
    base_cost: float = 0.10             # relative compute/USD cost per request
    base_ttft_ms: float = 220.0
    base_tpot_ms: float = 24.0          # time per output token (ms)
    tau_load_ms: float = 2500.0         # cold-load time estimate (ms)
    provider: str = "ollama"            # "ollama" | "openai" | "vllm" | "mock"
    supports_reasoning_effort: bool = True
    effort_quality_gain: dict[ReasoningEffort, float] = field(
        default_factory=lambda: {
            ReasoningEffort.LOW: 0.0,
            ReasoningEffort.MEDIUM: 0.08,
            ReasoningEffort.HIGH: 0.15,
        }
    )
    effort_latency_mult: dict[ReasoningEffort, float] = field(
        default_factory=lambda: {
            ReasoningEffort.LOW: 1.0,
            ReasoningEffort.MEDIUM: 1.55,
            ReasoningEffort.HIGH: 2.35,
        }
    )
    effort_cost_mult: dict[ReasoningEffort, float] = field(
        default_factory=lambda: {
            ReasoningEffort.LOW: 1.0,
            ReasoningEffort.MEDIUM: 1.35,
            ReasoningEffort.HIGH: 1.85,
        }
    )

    def has_capabilities(self, required: frozenset[Capability] | set[Capability]) -> bool:
        return set(required).issubset(self.capabilities)

    def matches_policy(self, required_tags: frozenset[str] | set[str]) -> bool:
        return set(required_tags).issubset(self.policy_tags)


@dataclass
class RequestSpec:
    request_id: str
    prompt: str
    messages: list[dict[str, Any]] = field(default_factory=list)
    session_id: str = ""
    prefix_hash: str = ""
    task_category: str = "chat"         # "chat" | "coding" | "reasoning" | "vision" | "tool_use"
    estimated_tokens: int = 512
    max_output_tokens: int = 256
    required_capabilities: frozenset[Capability] = field(default_factory=lambda: frozenset({Capability.CHAT}))
    policy_tags: frozenset[str] = field(default_factory=frozenset)
    priority: float = 5.0               # higher = more urgent (e.g. 0=batch, 5=chat, 9=interactive/voice)
    deadline_ms: float = 30_000.0
    created_at_ms: float = field(default_factory=lambda: time.monotonic() * 1000.0)
    slo_ttft_ms: float = 1500.0
    reasoning_effort: ReasoningEffort = ReasoningEffort.LOW
    force_think: bool = False
    tools: list[dict[str, Any]] | None = None
    response_format: Any = None
    temperature: float = 0.7
    metadata: dict[str, Any] = field(default_factory=dict)

    def remaining_deadline_ms(self, now_ms: float | None = None) -> float:
        cur = time.monotonic() * 1000.0 if now_ms is None else now_ms
        return max(0.0, (self.created_at_ms + self.deadline_ms) - cur)

    def is_expired(self, now_ms: float | None = None) -> bool:
        return self.remaining_deadline_ms(now_ms) <= 0.0


@dataclass
class KVBlock:
    block_id: str
    model_id: str
    session_id: str
    prefix_hash: str
    size_mb: float
    tier: str = "vram"                  # "vram" | "host" | "nvme"
    ref_count: int = 0
    created_at_ms: float = field(default_factory=lambda: time.monotonic() * 1000.0)
    last_access_ms: float = field(default_factory=lambda: time.monotonic() * 1000.0)


@dataclass
class PrefixCacheEntry:
    prefix_hash: str
    model_id: str
    block_ids: list[str]
    token_count: int
    tier: str = "vram"
    hit_count: int = 0
    last_hit_ms: float = field(default_factory=lambda: time.monotonic() * 1000.0)


@dataclass
class ResidencyRecord:
    model_id: str
    pool: ModelPool
    mem_mb: float
    resident: bool = False
    loaded_at_ms: float = 0.0
    last_used_ms: float = 0.0
    in_flight: int = 0
    kv_blocks_vram: int = 0
    kv_blocks_host: int = 0
    kv_blocks_nvme: int = 0


@dataclass
class LagrangeMultipliers:
    lambda_c: float = 0.25
    lambda_l: float = 0.35
    lambda_s: float = 0.45
    lambda_p: float = 0.20
    min_val: float = 0.01
    max_val: float = 5.0

    def clamp(self) -> None:
        self.lambda_c = min(self.max_val, max(self.min_val, self.lambda_c))
        self.lambda_l = min(self.max_val, max(self.min_val, self.lambda_l))
        self.lambda_s = min(self.max_val, max(self.min_val, self.lambda_s))
        self.lambda_p = min(self.max_val, max(self.min_val, self.lambda_p))

    def snapshot(self) -> dict[str, float]:
        return {
            "lambda_c": round(self.lambda_c, 4),
            "lambda_l": round(self.lambda_l, 4),
            "lambda_s": round(self.lambda_s, 4),
            "lambda_p": round(self.lambda_p, 4),
        }


@dataclass(frozen=True)
class SLOTargets:
    target_cost: float = 0.25
    target_ttft_ms: float = 1200.0
    target_swap_rate: float = 0.10      # fraction of requests causing a cold weight swap
    target_queue_pressure: float = 0.35
    eta_c: float = 0.08
    eta_l: float = 0.10
    eta_s: float = 0.12
    eta_p: float = 0.08
    ewma_alpha: float = 0.25


@dataclass(frozen=True)
class MemoryConfig:
    total_vram_mb: int = 4096
    host_kv_mb: int = 2048
    nvme_kv_mb: int = 8192
    dwell_timer_ms: float = 15_000.0    # T_dwell: minimum residency before burst eviction
    swap_cooldown_ms: float = 5_000.0   # T_cd: per-device cooldown between weight swaps
    default_kv_block_mb: float = 16.0
    eviction_deadline_ms: float = 5_000.0


@dataclass
class CandidateScore:
    model_id: str
    effort: ReasoningEffort
    utility: float
    q_hat: float
    c_hat: float
    l_eff: float
    swap_penalty: float
    queue_pressure: float
    resident: bool
    prefix_hit: bool
    note: str = ""


@dataclass
class RoutingDecision:
    selected_model: str
    effort: ReasoningEffort
    cold_swap_needed: bool
    used_warm_effort_escalation: bool
    fallback_chain: list[str]
    scores: list[CandidateScore]
    routing_ms: float
    reason: str = ""


@dataclass
class EvictionPlan:
    ok: bool
    target_model: str
    required_mb: float
    freed_mb: float = 0.0
    reused_prefix_blocks: list[str] = field(default_factory=list)
    offloaded_kv_blocks: list[str] = field(default_factory=list)
    preempted_kv_blocks: list[str] = field(default_factory=list)
    evicted_weights: list[str] = field(default_factory=list)
    victim_scores: dict[str, float] = field(default_factory=dict)
    swap_bytes: int = 0
    retry_after_ms: int = 0
    abort_reason: str = ""


@dataclass
class InferenceResponse:
    model_id: str
    content: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    ttft_ms: float = 0.0
    tpot_ms: float = 0.0
    total_ms: float = 0.0
    load_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    cache_hit: bool = False
    reasoning_effort: ReasoningEffort = ReasoningEffort.LOW
    escalated: bool = False
    cold_loaded: bool = False
    verifier_score: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class TelemetryEvent:
    kind: str
    ts_ms: float = field(default_factory=lambda: time.monotonic() * 1000.0)
    model_id: str = ""
    category: str = "chat"
    data: dict[str, Any] = field(default_factory=dict)
