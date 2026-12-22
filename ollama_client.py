"""Minimal async client for Ollama's native REST API.

The native API (not the OpenAI-compatible one) is used because it supports
``keep_alive``, ``repeat_penalty``, per-message ``images`` and streamed tool calls.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, AsyncIterator

import httpx

import cloud_brain
from config import LLM

log = logging.getLogger("jarvis.ollama")


class OllamaError(RuntimeError):
    pass


class OllamaClient:
    def __init__(self, host: str = LLM.host) -> None:
        self.host = host.rstrip("/")
        self._client = httpx.AsyncClient(base_url=self.host, timeout=httpx.Timeout(LLM.request_timeout_s, connect=5.0))
        self.model = LLM.model
        self.supports_think_flag = True
        self.last_metrics: dict[str, Any] = {}

    async def close(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------------ setup
    async def version(self) -> str:
        r = await self._client.get("/api/version")
        r.raise_for_status()
        return r.json().get("version", "?")

    async def list_models(self) -> list[str]:
        r = await self._client.get("/api/tags")
        r.raise_for_status()
        return [m["name"] for m in r.json().get("models", [])]

    async def resolve_model(self) -> str:
        """Use the configured model, else the first installed fallback."""
        installed = await self.list_models()
        names = set(installed) | {n.removesuffix(":latest") for n in installed}
        for cand in (LLM.model, *LLM.fallback_models):
            if cand in names:
                self.model = cand
                return cand
        raise OllamaError(
            f"None of the configured models are installed ({LLM.model}). Run: ollama pull {LLM.model}"
        )

    async def warm_up(self) -> None:
        """Load the chat + embedding models into VRAM and pin them (keep_alive=-1)."""
        from openjutsu import gpu_reserved

        if gpu_reserved():
            return
        await self._client.post("/api/chat", json={"model": self.model, "messages": [], "keep_alive": LLM.keep_alive,
                                                   "options": {"num_ctx": LLM.num_ctx}})
        try:
            await self.embed(["warm up"])
        except Exception as e:
            log.warning("embedding model warm-up failed: %s", e)

    # ------------------------------------------------------------------- chat
    def _options(self, overrides: dict | None) -> dict:
        opts = {
            "temperature": LLM.temperature,
            "top_p": LLM.top_p,
            "repeat_penalty": LLM.repeat_penalty,
            "frequency_penalty": LLM.frequency_penalty,
            "num_predict": LLM.max_tokens,
            "num_ctx": LLM.num_ctx,
        }
        if overrides:
            opts.update(overrides)
        return opts

    @staticmethod
    def _clean_messages(messages: list[dict]) -> list[dict]:
        """Drop private keys (e.g. _cont) that Ollama's schema rejects."""
        return [{k: v for k, v in m.items() if not str(k).startswith("_")} for m in messages]

    def _payload(self, messages, tools, options, stream, fmt) -> dict:
        from openjutsu import gpu_reserved

        body: dict[str, Any] = {
            "model": self.model,
            "messages": self._clean_messages(messages),
            "stream": stream,
            "keep_alive": LLM.keep_alive,
            "options": self._options(options),
        }
        if gpu_reserved():
            body["options"]["num_gpu"] = 0
            body["keep_alive"] = 0
        if tools:
            body["tools"] = tools
        if fmt is not None:
            body["format"] = fmt
        if self.supports_think_flag:
            body["think"] = False
        return body

    async def chat_stream(
        self, messages: list[dict], tools: list[dict] | None = None, options: dict | None = None,
        *, model_override: str | None = None, category: str = "chat",
    ) -> AsyncIterator[dict]:
        """Yield raw stream chunks: ``{"message": {"content": ..., "tool_calls": [...]}, "done": bool}``."""
        from trace_logger import sample_gpu_watts, traces

        if cloud_brain.active() and not any(m.get("images") for m in messages):
            started = False
            try:
                async for chunk in cloud_brain.astream(self._clean_messages(messages), tools, options):
                    started = True
                    yield chunk
                return
            except cloud_brain.CloudError as e:
                if started:
                    raise OllamaError(str(e)) from e
                log.warning("cloud brain failed, answering locally: %s", e)

        active_model = model_override or self.model
        orig_model = self.model
        self.model = active_model
        t0 = time.perf_counter()
        ttft_ms = 0.0
        load_ms = 0.0
        prompt_eval_ms = 0.0
        tokens_out = 0
        cause_hint = ""
        try:
            for attempt in range(2):
                body = self._payload(messages, tools, options, True, None)
                async with self._client.stream("POST", "/api/chat", json=body) as r:
                    if r.status_code != 200:
                        err = (await r.aread()).decode(errors="replace")
                        if attempt == 0 and "think" in err and self.supports_think_flag:
                            self.supports_think_flag = False
                            continue
                        raise OllamaError(f"chat failed ({r.status_code}): {err[:300]}")
                    async for line in r.aiter_lines():
                        if not line.strip():
                            continue
                        chunk = json.loads(line)
                        if "error" in chunk:
                            raise OllamaError(chunk["error"])
                        msg = chunk.get("message") or {}
                        if ttft_ms == 0.0 and (msg.get("content") or msg.get("tool_calls")):
                            ttft_ms = (time.perf_counter() - t0) * 1000.0
                        if chunk.get("done"):
                            load_ms = (chunk.get("load_duration") or 0) / 1e6
                            prompt_eval_ms = (chunk.get("prompt_eval_duration") or 0) / 1e6
                            tokens_out = int(chunk.get("eval_count") or 0)
                            if load_ms > 1500:
                                cause_hint = "model_reload"
                            elif prompt_eval_ms > 1000:
                                cause_hint = "prompt_cache_miss"
                            elif ttft_ms > 2500:
                                cause_hint = "tail_latency"
                            if cause_hint:
                                log.warning(
                                    "latency tail (%s): ttft=%.0fms load=%.0fms prompt_eval=%.0fms model=%s",
                                    cause_hint, ttft_ms, load_ms, prompt_eval_ms, active_model,
                                )
                        yield chunk
                    total_ms = (time.perf_counter() - t0) * 1000.0
                    self.last_metrics = {
                        "model": active_model,
                        "ttft_ms": round(ttft_ms, 1),
                        "total_ms": round(total_ms, 1),
                        "load_ms": round(load_ms, 1),
                        "prompt_eval_ms": round(prompt_eval_ms, 1),
                        "tokens_out": tokens_out,
                        "cause_hint": cause_hint,
                    }
                    traces.record(
                        category=category, model=active_model, outcome="success",
                        ttft_ms=ttft_ms, total_ms=total_ms, load_ms=load_ms,
                        prompt_eval_ms=prompt_eval_ms, tokens_out=tokens_out,
                        power_watts=sample_gpu_watts(), cause_hint=cause_hint,
                    )
                    return
        finally:
            self.model = orig_model

    async def chat_with_fallback(
        self,
        messages: list[dict],
        *,
        small_model: str,
        large_model: str,
        tools: list[dict] | None = None,
        options: dict | None = None,
        category: str = "chat",
    ) -> tuple[dict, str, bool]:
        """Small-model-first routing: try ``small_model`` and retry on ``large_model`` if weak/empty."""
        from trace_logger import traces

        orig = self.model
        try:
            self.model = small_model
            msg = await self.chat(messages, options=options, tools=tools)
            content = (msg.get("content") or "").strip()
            calls = msg.get("tool_calls") or []
            uncertain = (
                not content and not calls
            ) or any(
                p in content.lower()
                for p in ("i'm not sure", "i cannot verify", "unable to determine")
            )
            if not uncertain:
                return msg, small_model, False
            log.info("small model %s returned uncertain/empty; escalating to %s", small_model, large_model)
        except Exception as e:
            log.warning("small model %s failed (%s); escalating to %s", small_model, e, large_model)
        finally:
            self.model = orig

        t0 = time.perf_counter()
        try:
            self.model = large_model
            msg = await self.chat(messages, options=options, tools=tools)
            traces.record(
                category=category, model=large_model, escalated_from=small_model,
                outcome="success", total_ms=(time.perf_counter() - t0) * 1000.0,
            )
            return msg, large_model, True
        finally:
            self.model = orig

    async def chat(
        self, messages: list[dict], options: dict | None = None, fmt: Any = None, tools: list[dict] | None = None
    ) -> dict:
        for attempt in range(2):
            r = await self._client.post("/api/chat", json=self._payload(messages, tools, options, False, fmt))
            if r.status_code != 200:
                if attempt == 0 and "think" in r.text and self.supports_think_flag:
                    self.supports_think_flag = False
                    continue
                raise OllamaError(f"chat failed ({r.status_code}): {r.text[:300]}")
            return r.json().get("message", {})
        raise OllamaError("chat failed")

    async def describe_image(self, image_b64: str, prompt: str, max_tokens: int = 120) -> str:
        """One-shot vision question that never touches conversation history."""
        msg = await self.chat(
            [
                {"role": "system", "content": "You are a precise visual analyst. Answer in plain, compact sentences."},
                {"role": "user", "content": prompt, "images": [image_b64]},
            ],
            options={"num_predict": max_tokens, "temperature": 0.2, "repeat_penalty": 1.1},
        )
        return (msg.get("content") or "").strip()

    # -------------------------------------------------------------- embedding
    async def embed(self, texts: list[str]) -> list[list[float]]:
        from openjutsu import gpu_reserved

        payload = {"model": LLM.embed_model, "input": texts, "keep_alive": LLM.keep_alive}
        if gpu_reserved():
            payload.update(options={"num_gpu": 0}, keep_alive=0)
        r = await self._client.post("/api/embed", json=payload)
        if r.status_code != 200:
            raise OllamaError(f"embed failed ({r.status_code}): {r.text[:200]}")
        return r.json()["embeddings"]
