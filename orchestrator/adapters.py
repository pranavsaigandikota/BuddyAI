"""Pluggable inference adapter protocol plus Ollama, OpenAI-compat, vLLM, and Mock adapters."""
from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Protocol

import httpx

import net_policy
from orchestrator.models import (
    AdapterError,
    InferenceResponse,
    ModelSpec,
    ReasoningEffort,
    RequestSpec,
)


class InferenceAdapter(Protocol):
    async def load(self, model_id: str, deadline_s: float) -> float: ...
    async def unload(self, model_id: str) -> None: ...
    async def generate(
        self,
        model: ModelSpec,
        request: RequestSpec,
        reasoning_effort: ReasoningEffort,
        deadline_s: float,
    ) -> InferenceResponse: ...
    async def offload_kv(self, model_id: str, block_ids: list[str]) -> int: ...
    async def health(self) -> bool: ...


def _classify_http_error(status: int, text: str) -> str:
    low = (text or "").lower()
    if "out of memory" in low or ("cuda" in low and "memory" in low) or "oom" in low:
        return "oom"
    if status == 404 or "model" in low and "not found" in low:
        return "model_missing"
    if status == 429:
        return "rate_limit"
    if status >= 500:
        return "error_5xx"
    if status in (408, 504):
        return "timeout"
    return "error_4xx"


def _parse_semver(ver: str) -> tuple[int, int, int] | None:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", ver or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)) if m else None


class OllamaAdapter:
    """Real async Ollama REST adapter with version-aware schema compatibility & strict error typing."""

    def __init__(self, host: str = "http://127.0.0.1:11434", *, num_ctx: int = 4096) -> None:
        self.host = host.rstrip("/")
        self.num_ctx = num_ctx
        self._client = httpx.AsyncClient(base_url=self.host, timeout=httpx.Timeout(120.0, connect=5.0))
        self.supports_schema_format = True
        self.supports_think_flag = True
        self._ver_checked = False

    async def close(self) -> None:
        await self._client.aclose()

    async def _ensure_version(self) -> None:
        if self._ver_checked:
            return
        try:
            r = await self._client.get("/api/version", timeout=3.0)
            if r.status_code == 200:
                parsed = _parse_semver(r.json().get("version", ""))
                if parsed is not None:
                    self.supports_schema_format = parsed >= (0, 5, 0)
                    self.supports_think_flag = parsed >= (0, 9, 0)
                self._ver_checked = True
        except Exception:
            pass

    async def health(self) -> bool:
        try:
            r = await self._client.get("/api/tags", timeout=2.0)
            return r.status_code == 200
        except Exception:
            return False

    async def load(self, model_id: str, deadline_s: float) -> float:
        net_policy.check_model(model_id)
        t0 = time.monotonic()
        try:
            r = await self._client.post(
                "/api/chat",
                json={"model": model_id, "messages": [], "options": {"num_ctx": self.num_ctx}},
                timeout=max(1.0, deadline_s),
            )
        except httpx.TimeoutException as exc:
            raise AdapterError(f"Ollama load timeout for {model_id}", kind="timeout") from exc
        except httpx.ConnectError as exc:
            raise AdapterError(f"Ollama unreachable: {exc}", kind="connect") from exc
        if r.status_code != 200:
            raise AdapterError(
                f"Ollama load failed ({r.status_code}): {r.text[:200]}",
                status_code=r.status_code,
                kind=_classify_http_error(r.status_code, r.text),
            )
        return (time.monotonic() - t0) * 1000.0

    async def unload(self, model_id: str) -> None:
        try:
            await self._client.post("/api/generate", json={"model": model_id, "keep_alive": 0}, timeout=10.0)
        except Exception:
            pass

    async def offload_kv(self, model_id: str, block_ids: list[str]) -> int:
        # Ollama manages KV cache internally; report logical release count cleanly.
        return len(block_ids)

    async def generate(
        self,
        model: ModelSpec,
        request: RequestSpec,
        reasoning_effort: ReasoningEffort,
        deadline_s: float,
    ) -> InferenceResponse:
        await self._ensure_version()
        msgs = list(request.messages) if request.messages else [{"role": "user", "content": request.prompt}]
        fmt = request.response_format
        if isinstance(fmt, dict) and not self.supports_schema_format:
            schema_txt = json.dumps(fmt, ensure_ascii=False)
            inst = f"Respond with ONLY a valid JSON object matching this JSON Schema:\n{schema_txt}"
            if msgs and msgs[0].get("role") == "system":
                msgs = [dict(msgs[0], content=f"{msgs[0].get('content', '')}\n\n{inst}".strip()), *msgs[1:]]
            else:
                msgs = [{"role": "system", "content": inst}, *msgs]
            fmt = "json"

        payload: dict[str, Any] = {
            "model": model.id,
            "messages": msgs,
            "stream": False,
            "options": {
                "temperature": request.temperature,
                "num_ctx": min(self.num_ctx, model.context_limit),
                "num_predict": request.max_output_tokens,
            },
        }
        if request.tools:
            payload["tools"] = request.tools
        if fmt is not None:
            payload["format"] = fmt
        if self.supports_think_flag:
            payload["think"] = reasoning_effort == ReasoningEffort.HIGH or request.force_think

        t0 = time.monotonic()
        try:
            for attempt in range(2):
                r = await self._client.post("/api/chat", json=payload, timeout=max(0.5, deadline_s))
                if r.status_code == 200:
                    data = r.json()
                    msg = data.get("message") or {}
                    total_ms = (time.monotonic() - t0) * 1000.0
                    load_ms = (data.get("load_duration") or 0) / 1e6
                    prompt_ms = (data.get("prompt_eval_duration") or 0) / 1e6
                    eval_ms = (data.get("eval_duration") or 0) / 1e6
                    out_tok = int(data.get("eval_count") or 0)
                    in_tok = int(data.get("prompt_eval_count") or 0)
                    return InferenceResponse(
                        model_id=model.id,
                        content=(msg.get("content") or ""),
                        tool_calls=list(msg.get("tool_calls") or []),
                        ttft_ms=round(load_ms + prompt_ms, 1),
                        tpot_ms=round(eval_ms / max(1, out_tok), 2),
                        total_ms=round(total_ms, 1),
                        load_ms=round(load_ms, 1),
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        cost=model.base_cost * model.effort_cost_mult.get(reasoning_effort, 1.0),
                        reasoning_effort=reasoning_effort,
                        cold_loaded=load_ms > 1000.0,
                    )
                err = r.text
                if attempt == 0 and isinstance(request.response_format, dict) and "chatrequest.format" in err.lower():
                    self.supports_schema_format = False
                    payload["format"] = "json"
                    continue
                if attempt == 0 and "think" in err.lower() and "think" in payload:
                    self.supports_think_flag = False
                    payload.pop("think", None)
                    continue
                retry_hdr = r.headers.get("retry-after")
                retry_ms = int(float(retry_hdr) * 1000) if retry_hdr and retry_hdr.isdigit() else None
                raise AdapterError(
                    f"Ollama HTTP {r.status_code}: {err[:240]}",
                    status_code=r.status_code,
                    kind=_classify_http_error(r.status_code, err),
                    retry_after_ms=retry_ms,
                )
        except httpx.TimeoutException as exc:
            raise AdapterError(f"Ollama timeout for {model.id}", kind="timeout") from exc
        except httpx.ConnectError as exc:
            raise AdapterError(f"Ollama unreachable: {exc}", kind="connect") from exc
        raise AdapterError("Ollama request failed", kind="error_5xx")


class OpenAICompatAdapter:
    """Real async adapter for OpenAI / LM Studio / llama.cpp compatible /v1/chat/completions endpoints."""

    def __init__(self, base_url: str, *, api_key: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.AsyncClient(base_url=self.base_url, headers=headers, timeout=httpx.Timeout(120.0, connect=5.0))

    async def close(self) -> None:
        await self._client.aclose()

    async def health(self) -> bool:
        try:
            r = await self._client.get("/v1/models", timeout=3.0)
            return r.status_code == 200
        except Exception:
            return False

    async def load(self, model_id: str, deadline_s: float) -> float:
        t0 = time.monotonic()
        ok = await self.health()
        if not ok:
            raise AdapterError(f"OpenAI-compat endpoint unreachable for {model_id}", kind="connect")
        return (time.monotonic() - t0) * 1000.0

    async def unload(self, model_id: str) -> None:
        return None

    async def offload_kv(self, model_id: str, block_ids: list[str]) -> int:
        return len(block_ids)

    async def generate(
        self,
        model: ModelSpec,
        request: RequestSpec,
        reasoning_effort: ReasoningEffort,
        deadline_s: float,
    ) -> InferenceResponse:
        msgs = list(request.messages) if request.messages else [{"role": "user", "content": request.prompt}]
        payload: dict[str, Any] = {
            "model": model.id,
            "messages": msgs,
            "temperature": request.temperature,
            "max_tokens": request.max_output_tokens,
        }
        if model.supports_reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort.value
        if request.tools:
            payload["tools"] = request.tools
        if request.response_format is not None:
            payload["response_format"] = (
                {"type": "json_object"}
                if request.response_format == "json"
                else {"type": "json_schema", "json_schema": {"name": "response", "schema": request.response_format}}
            )

        t0 = time.monotonic()
        try:
            r = await self._client.post("/v1/chat/completions", json=payload, timeout=max(0.5, deadline_s))
        except httpx.TimeoutException as exc:
            raise AdapterError(f"OpenAI-compat timeout for {model.id}", kind="timeout") from exc
        except httpx.ConnectError as exc:
            raise AdapterError(f"OpenAI-compat unreachable: {exc}", kind="connect") from exc

        if r.status_code != 200:
            retry_hdr = r.headers.get("retry-after")
            retry_ms = int(float(retry_hdr) * 1000) if retry_hdr and retry_hdr.isdigit() else None
            raise AdapterError(
                f"OpenAI-compat HTTP {r.status_code}: {r.text[:240]}",
                status_code=r.status_code,
                kind=_classify_http_error(r.status_code, r.text),
                retry_after_ms=retry_ms,
            )

        data = r.json()
        total_ms = (time.monotonic() - t0) * 1000.0
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        usage = data.get("usage") or {}
        out_tok = int(usage.get("completion_tokens") or 0)
        in_tok = int(usage.get("prompt_tokens") or 0)
        return InferenceResponse(
            model_id=model.id,
            content=(msg.get("content") or ""),
            tool_calls=list(msg.get("tool_calls") or []),
            ttft_ms=round(total_ms * 0.4, 1),
            tpot_ms=round((total_ms * 0.6) / max(1, out_tok), 2),
            total_ms=round(total_ms, 1),
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost=model.base_cost * model.effort_cost_mult.get(reasoning_effort, 1.0),
            reasoning_effort=reasoning_effort,
        )


class VLLMAdapter(OpenAICompatAdapter):
    """vLLM adapter adding /health probe and KV-prefix offload accounting."""

    async def health(self) -> bool:
        try:
            r = await self._client.get("/health", timeout=3.0)
            return r.status_code == 200
        except Exception:
            return await super().health()


class MockAdapter:
    """High-fidelity async simulator for adversarial tests and comparative benchmarks."""

    def __init__(self, models: dict[str, ModelSpec], *, sleep_scale: float = 0.0) -> None:
        self.models = models
        self.sleep_scale = sleep_scale
        self.load_counts: dict[str, int] = {}
        self.unload_counts: dict[str, int] = {}
        self.generate_counts: dict[str, int] = {}
        self.active_loads: dict[str, int] = {}
        self.max_concurrent_loads: dict[str, int] = {}
        self.fault_queue: dict[str, list[AdapterError]] = {}
        self.delay_override_ms: dict[str, float] = {}

    def inject_fault(self, model_id: str, error: AdapterError, *, count: int = 1) -> None:
        self.fault_queue.setdefault(model_id, []).extend([error] * count)

    async def health(self) -> bool:
        return True

    async def load(self, model_id: str, deadline_s: float) -> float:
        self.active_loads[model_id] = self.active_loads.get(model_id, 0) + 1
        self.max_concurrent_loads[model_id] = max(
            self.max_concurrent_loads.get(model_id, 0),
            self.active_loads[model_id],
        )
        self.load_counts[model_id] = self.load_counts.get(model_id, 0) + 1
        try:
            sp = self.models[model_id]
            load_ms = self.delay_override_ms.get(model_id, sp.tau_load_ms)
            if self.sleep_scale > 0:
                await asyncio.sleep(min(deadline_s, (load_ms / 1000.0) * self.sleep_scale))
            else:
                await asyncio.sleep(0)
            faults = self.fault_queue.get(model_id)
            if faults:
                raise faults.pop(0)
            return load_ms
        finally:
            self.active_loads[model_id] -= 1

    async def unload(self, model_id: str) -> None:
        self.unload_counts[model_id] = self.unload_counts.get(model_id, 0) + 1
        await asyncio.sleep(0)

    async def offload_kv(self, model_id: str, block_ids: list[str]) -> int:
        return len(block_ids)

    async def generate(
        self,
        model: ModelSpec,
        request: RequestSpec,
        reasoning_effort: ReasoningEffort,
        deadline_s: float,
    ) -> InferenceResponse:
        self.generate_counts[model.id] = self.generate_counts.get(model.id, 0) + 1
        faults = self.fault_queue.get(model.id)
        if faults:
            raise faults.pop(0)

        effort_mult = model.effort_latency_mult.get(reasoning_effort, 1.0)
        ttft_ms = model.base_ttft_ms * effort_mult
        tpot_ms = model.base_tpot_ms * (0.9 + 0.1 * effort_mult)
        out_tokens = min(request.max_output_tokens, 64)
        total_ms = ttft_ms + tpot_ms * out_tokens
        if self.sleep_scale > 0:
            await asyncio.sleep(min(deadline_s, (total_ms / 1000.0) * self.sleep_scale))
        else:
            await asyncio.sleep(0)
        quality = min(1.0, model.base_quality + model.effort_quality_gain.get(reasoning_effort, 0.0))
        cost = model.base_cost * model.effort_cost_mult.get(reasoning_effort, 1.0)
        return InferenceResponse(
            model_id=model.id,
            content=f"[{model.id}:{reasoning_effort.value}] reply to {request.prompt[:40]}",
            ttft_ms=round(ttft_ms, 1),
            tpot_ms=round(tpot_ms, 2),
            total_ms=round(total_ms, 1),
            input_tokens=request.estimated_tokens,
            output_tokens=out_tokens,
            cost=round(cost, 4),
            reasoning_effort=reasoning_effort,
            verifier_score=round(quality, 4),
        )
