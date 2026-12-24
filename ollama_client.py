"""Minimal async client for Ollama's native REST API.

The native API (not the OpenAI-compatible one) is used because it supports
``keep_alive``, ``repeat_penalty``, per-message ``images`` and streamed tool calls.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Any, AsyncIterator
import urllib.error
import urllib.request

import httpx

import cloud_brain
import net_policy
from config import LLM
from fit import fitter

log = logging.getLogger("jarvis.ollama")

_SCHEMA_FORMAT_ERR = ("chatrequest.format", "cannot unmarshal object into go struct field")
_JSON_SCHEMA_SUPPORT_CACHE: dict[str, bool] = {}


def _parse_semver(ver: str) -> tuple[int, int, int] | None:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", ver or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)


def _is_format_object_error(text: str) -> bool:
    low = (text or "").lower()
    return any(tok in low for tok in _SCHEMA_FORMAT_ERR)


def _is_embed_model(name: str) -> bool:
    low = (name or "").lower()
    return "embed" in low or "bge-" in low


def _apply_format_compat(
    messages: list[dict], fmt: Any, supports_schema: bool
) -> tuple[list[dict], Any]:
    """Downgrade dict JSON Schema ``format`` to ``"json"`` + schema instruction for Ollama < 0.5.0."""
    if not isinstance(fmt, dict) or supports_schema:
        return messages, fmt
    schema_txt = json.dumps(fmt, ensure_ascii=False)
    instruction = (
        "Respond with ONLY a single valid JSON object (no markdown fences, no prose) "
        f"matching this JSON Schema:\n{schema_txt}"
    )
    patched = [dict(m) for m in messages]
    if patched and patched[0].get("role") == "system":
        patched[0]["content"] = f"{patched[0].get('content', '').rstrip()}\n\n{instruction}".strip()
    else:
        patched.insert(0, {"role": "system", "content": instruction})
    return patched, "json"


def _friendly_http_error(status: int, text: str) -> str:
    low = (text or "").lower()
    if status == 400:
        if _is_format_object_error(text):
            return "Your Ollama version is outdated for structured output; Buddy switched to compatibility mode."
        return f"The AI backend rejected the request (HTTP 400): {text[:180]}"
    if status == 404:
        return "The requested AI model isn't installed yet. Buddy can fall back to an installed model."
    if status == 429:
        return "The AI backend is busy right now (HTTP 429). Retrying shortly."
    if status >= 500:
        return f"The AI backend hit a temporary error (HTTP {status})."
    return f"chat failed ({status}): {text[:240]}"


def _retry_after_s(headers: Any, attempt: int) -> float:
    raw = None
    try:
        raw = headers.get("retry-after")
    except Exception:
        pass
    if raw:
        try:
            return min(3.0, max(0.25, float(raw)))
        except ValueError:
            pass
    return min(2.0, 0.35 * (2 ** attempt))


def _strip_think_if_needed(body: dict, err_text: str) -> bool:
    if "think" in body and "think" in (err_text or "").lower():
        body.pop("think", None)
        return True
    return False


def post_chat_sync(host: str, body: dict, timeout: int = 300) -> dict:
    """Synchronous ``POST /api/chat`` with automatic fallback for older Ollama versions."""
    net_policy.check_model(body.get("model"))
    base = host.rstrip("/")
    supports_schema = _JSON_SCHEMA_SUPPORT_CACHE.get(base, True)
    req_body = dict(body)
    orig_messages = req_body.get("messages") or []
    orig_fmt = req_body.get("format")

    for attempt in range(3):
        msgs, fmt = _apply_format_compat(orig_messages, orig_fmt, supports_schema)
        req_body["messages"] = msgs
        if fmt is None:
            req_body.pop("format", None)
        else:
            req_body["format"] = fmt
        req = urllib.request.Request(
            f"{base}/api/chat",
            data=json.dumps(req_body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            err_text = e.read().decode("utf-8", "replace")
            if attempt < 2 and isinstance(orig_fmt, dict) and supports_schema and _is_format_object_error(err_text):
                supports_schema = False
                _JSON_SCHEMA_SUPPORT_CACHE[base] = False
                log.info("Ollama server does not support JSON Schema format objects; falling back to format='json'")
                continue
            if attempt < 2 and _strip_think_if_needed(req_body, err_text):
                continue
            raise OllamaError(f"chat failed ({e.code}): {err_text[:300]}") from e
    raise OllamaError("chat failed")


class OllamaError(RuntimeError):
    pass


def _speed(tokens: int, seconds: float) -> float:
    """Tokens a second, or 0 when the reply was too short to measure ("42" once came out as 650,000)."""
    return round(tokens / seconds, 1) if tokens >= 8 and seconds > 0 else 0.0


class OllamaClient:
    def __init__(self, host: str = LLM.host) -> None:
        self.host = host.rstrip("/")
        self._client = httpx.AsyncClient(base_url=self.host, timeout=httpx.Timeout(LLM.request_timeout_s, connect=5.0))
        self.model = LLM.model
        self.supports_think_flag = True
        self.supports_json_schema_format = _JSON_SCHEMA_SUPPORT_CACHE.get(self.host, True)
        self.server_version = ""
        self.num_ctx = self._resolve_num_ctx()
        self.last_metrics: dict[str, Any] = {}

    @staticmethod
    def _resolve_num_ctx() -> int:
        if os.environ.get("JARVIS_NUM_CTX"):
            return LLM.num_ctx
        try:
            import hw_setup

            return hw_setup.recommended_num_ctx(hw_setup.detect_specs())
        except Exception:
            return LLM.num_ctx

    async def close(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------------ setup
    async def version(self) -> str:
        r = await self._client.get("/api/version")
        r.raise_for_status()
        ver = r.json().get("version", "?")
        self.server_version = ver
        parsed = _parse_semver(ver)
        if parsed is not None:
            # Structured JSON Schema `format` objects require Ollama >= 0.5.0.
            self.supports_json_schema_format = parsed >= (0, 5, 0)
            _JSON_SCHEMA_SUPPORT_CACHE[self.host] = self.supports_json_schema_format
            # `think` boolean parameter was added in Ollama >= 0.9.0.
            if parsed < (0, 9, 0):
                self.supports_think_flag = False
            if parsed < (0, 5, 0):
                log.warning(
                    "Ollama %s is outdated (< 0.5.0); using format='json' compatibility mode. "
                    "Upgrade Ollama for native structured outputs and better VRAM use.",
                    ver,
                )
        return ver

    async def list_models(self) -> list[dict]:
        r = await self._client.get("/api/tags")
        r.raise_for_status()
        return r.json().get("models", [])

    async def list_model_names(self) -> list[str]:
        return [m["name"] for m in await self.list_models() if m.get("name")]

    async def model_capabilities(self, model: str | None = None) -> list[str] | None:
        """Return the model's reported capabilities, or None if they cannot be verified."""
        try:
            response = await self._client.post("/api/show", json={"model": model or self.model})
            if response.status_code != 200:
                return None
            data = response.json()
            caps = data.get("capabilities") if isinstance(data, dict) else None
            return caps if isinstance(caps, list) else None
        except (httpx.HTTPError, ValueError, TypeError):
            return None

    async def find_model(self, need: str, also: tuple[str, ...] = (), must_be_fast: bool = False) -> dict | None:
        """The best installed model that has the capability ``need`` (and ``also``), as name and capabilities."""
        import hw_setup

        specs, found = await asyncio.to_thread(hw_setup.detect_specs), []
        try:
            models = await self.list_models()
        except (httpx.HTTPError, ValueError):
            return None
        for m in models:
            name = m.get("name") or ""
            if not name or _is_embed_model(name) or net_policy.is_remote_model(m):
                continue
            caps = await self.model_capabilities(name) or []
            if not {need, *also} <= set(caps):
                continue
            gb = int(m.get("size") or 0) / 1e9
            fits = specs.vram_gb >= hw_setup.MIN_VRAM_GB and gb * 1.2 + 1 <= specs.vram_gb
            if must_be_fast and not fits:
                continue
            # On the graphics card a bigger model is better, up to a point. Off it, small is the only quick choice.
            found.append(((fits, "tools" in caps, "thinking" not in caps, gb if fits and gb <= 9 else -gb), name, caps))
        if not found:
            return None
        _, name, caps = max(found, key=lambda f: f[0])
        return {"name": name, "capabilities": caps}

    async def resolve_model(self) -> str:
        """Pick the saved chat model, else universal default, else smallest compatible installed model."""
        raw_models = await self.list_models()
        installed = [m["name"] for m in raw_models if m.get("name")]
        names = set(installed) | {n.removesuffix(":latest") for n in installed}

        preferred: list[str] = []
        try:
            import pc_tools

            saved = pc_tools.chat_model()
            if saved:
                preferred.append(saved)
        except Exception:
            pass
        for cand in (LLM.model, *LLM.fallback_models):
            if cand and cand not in preferred:
                preferred.append(cand)

        candidates = []
        for cand in preferred:
            bare = cand.removesuffix(":latest")
            if cand in names:
                resolved = cand if cand in installed else f"{bare}:latest" if f"{bare}:latest" in installed else cand
            elif bare in names:
                resolved = bare if bare in installed else f"{bare}:latest"
            else:
                continue
            if resolved not in candidates:
                candidates.append(resolved)

        # Prefer models that can actually execute Buddy's tool calls. Ollama's
        # capabilities endpoint is optional on older servers; unknown is not a rejection.
        # Cloud entries are tiny stubs, so "smallest installed" would pick one and send the chat to ollama.com.
        chat_entries = [m for m in raw_models if m.get("name") and not _is_embed_model(m["name"])
                        and not net_policy.is_remote_model(m)]
        chat_entries.sort(key=lambda m: int(m.get("size") or 0))
        candidates.extend(m["name"] for m in chat_entries if m["name"] not in candidates)
        unsupported = []
        for cand in candidates:
            capabilities = await self.model_capabilities(cand)
            if isinstance(capabilities, list) and "tools" not in capabilities:
                unsupported.append(cand)
                continue
            self.model = cand
            if unsupported:
                log.warning("Skipped models without tool support (%s); using %s", ", ".join(unsupported), cand)
            return self.model
        if unsupported:
            self.model = unsupported[0]
            log.warning("No installed model reported tool support; %s can still be used for chat", self.model)
            return self.model

        raise OllamaError(
            f"No Ollama chat models are installed (default: {LLM.model}). Run: ollama pull {LLM.model}"
        )

    async def warm_up(self) -> None:
        """Load the chat + embedding models into VRAM and pin them (keep_alive=-1)."""
        from openjutsu import gpu_reserved

        if gpu_reserved():
            return
        await self._client.post("/api/chat", json=fitter.apply({
            "model": self.model, "messages": [], "keep_alive": LLM.keep_alive, "options": {"num_ctx": self.num_ctx}}))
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
            "num_ctx": self.num_ctx,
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

        net_policy.check_model(self.model)
        cleaned = self._clean_messages(messages)
        cleaned, compat_fmt = _apply_format_compat(cleaned, fmt, self.supports_json_schema_format)
        keep_alive: int | str = LLM.keep_alive
        try:
            import auto_runtime

            primary = ""
            try:
                import pc_tools

                primary = pc_tools.chat_model()
            except Exception:
                pass
            keep_alive = auto_runtime.keep_alive_for(self.model, primary_model=primary)
        except Exception:
            pass
        body: dict[str, Any] = {
            "model": self.model,
            "messages": cleaned,
            "stream": stream,
            "keep_alive": keep_alive,
            "options": self._options(options),
        }
        if gpu_reserved():
            body["options"]["num_gpu"] = 0
            body["keep_alive"] = 0
        else:
            body = fitter.apply(body)
        if tools:
            body["tools"] = tools
        if compat_fmt is not None:
            body["format"] = compat_fmt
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
        eval_dur_s = 0.0
        tokens_out = 0
        cause_hint = ""
        try:
            import auto_runtime

            auto_runtime.prepare_for_model(
                active_model,
                is_power_task=(category in ("coding", "reasoning", "deep research", "vision")),
                host=self.host,
            )
            auto_runtime.evictor.touch(active_model)
        except Exception:
            pass
        try:
            for attempt in range(3):
                body = self._payload(messages, tools, options, True, None)
                try:
                    stream_ctx = self._client.stream("POST", "/api/chat", json=body)
                    r = await stream_ctx.__aenter__()
                except (httpx.ConnectError, httpx.TimeoutException) as conn_err:
                    if attempt == 0:
                        try:
                            import auto_runtime

                            healed, _ = auto_runtime.ensure_ollama_healthy(self.host, wait_s=10.0)
                            if healed:
                                continue
                        except Exception:
                            pass
                    raise OllamaError(f"Ollama unreachable or timed out: {conn_err}") from conn_err
                try:
                    if r.status_code != 200:
                        err = (await r.aread()).decode(errors="replace")
                        if attempt < 2 and "think" in err.lower() and self.supports_think_flag:
                            self.supports_think_flag = False
                            continue
                        if attempt < 2 and r.status_code == 404:
                            try:
                                fallback = await self.resolve_model()
                                if fallback != self.model:
                                    log.warning("model %s missing (404); auto-switched to %s", self.model, fallback)
                                    self.model = active_model = fallback
                                    continue
                            except Exception:
                                pass
                        if attempt < 2 and r.status_code >= 500 and await asyncio.to_thread(fitter.failed, active_model, err):
                            continue
                        if attempt < 2 and r.status_code in (429, 500, 502, 503, 504):
                            await asyncio.sleep(_retry_after_s(r.headers, attempt))
                            continue
                        try:
                            import auto_runtime

                            low_err = err.lower()
                            auto_runtime.ledger.record_run(
                                active_model, category, ok=False,
                                oom=("out of memory" in low_err or "cuda" in low_err and "memory" in low_err),
                                error=err[:240],
                            )
                        except Exception:
                            pass
                        raise OllamaError(_friendly_http_error(r.status_code, err))
                    engine_error = ""
                    async for line in r.aiter_lines():
                        if not line.strip():
                            continue
                        chunk = json.loads(line)
                        if "error" in chunk:
                            engine_error = str(chunk["error"])
                            break
                        msg = chunk.get("message") or {}
                        if ttft_ms == 0.0 and (msg.get("content") or msg.get("tool_calls")):
                            ttft_ms = (time.perf_counter() - t0) * 1000.0
                        if chunk.get("done"):
                            await asyncio.to_thread(fitter.finished, active_model, chunk, body["options"])
                            load_ms = (chunk.get("load_duration") or 0) / 1e6
                            prompt_eval_ms = (chunk.get("prompt_eval_duration") or 0) / 1e6
                            eval_dur_s = (chunk.get("eval_duration") or 0) / 1e9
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
                    if engine_error:
                        # Asking again is only safe while nothing has been said yet.
                        again = await asyncio.to_thread(fitter.failed, active_model, engine_error)
                        if again and ttft_ms == 0.0 and attempt < 2:
                            continue
                        raise OllamaError(engine_error)
                    total_ms = (time.perf_counter() - t0) * 1000.0
                    tok_s = _speed(tokens_out, eval_dur_s)
                    self.last_metrics = {
                        "model": active_model,
                        "ttft_ms": round(ttft_ms, 1),
                        "total_ms": round(total_ms, 1),
                        "load_ms": round(load_ms, 1),
                        "prompt_eval_ms": round(prompt_eval_ms, 1),
                        "tokens_out": tokens_out,
                        "tokens_per_sec": tok_s,
                        "cause_hint": cause_hint,
                    }
                    traces.record(
                        category=category, model=active_model, outcome="success",
                        ttft_ms=ttft_ms, total_ms=total_ms, load_ms=load_ms,
                        prompt_eval_ms=prompt_eval_ms, tokens_out=tokens_out,
                        power_watts=sample_gpu_watts(), cause_hint=cause_hint,
                    )
                    try:
                        import auto_runtime

                        auto_runtime.ledger.record_run(
                            active_model, category, ok=True,
                            ttft_ms=ttft_ms, tokens_per_sec=tok_s, load_ms=load_ms,
                        )
                    except Exception:
                        pass
                    return
                finally:
                    await stream_ctx.__aexit__(None, None, None)
        finally:
            # This can run after the caller moved on, so never overwrite a model that was chosen in the meantime.
            if self.model == active_model:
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
        self, messages: list[dict], options: dict | None = None, fmt: Any = None, tools: list[dict] | None = None,
        *, model_override: str | None = None, category: str = "chat",
    ) -> dict:
        orig_model = self.model
        if model_override:
            self.model = model_override
        active_model = self.model
        t0 = time.perf_counter()
        try:
            import auto_runtime

            auto_runtime.evictor.touch(active_model)
        except Exception:
            pass
        try:
            for attempt in range(3):
                try:
                    body = self._payload(messages, tools, options, False, fmt)
                    r = await self._client.post("/api/chat", json=body)
                except (httpx.ConnectError, httpx.TimeoutException) as conn_err:
                    if attempt == 0:
                        try:
                            import auto_runtime

                            healed, _ = auto_runtime.ensure_ollama_healthy(self.host, wait_s=10.0)
                            if healed:
                                continue
                        except Exception:
                            pass
                    raise OllamaError(f"Ollama unreachable or timed out: {conn_err}") from conn_err
                if r.status_code != 200:
                    err = r.text
                    if attempt < 2 and isinstance(fmt, dict) and self.supports_json_schema_format and _is_format_object_error(err):
                        self.supports_json_schema_format = False
                        _JSON_SCHEMA_SUPPORT_CACHE[self.host] = False
                        log.info("Ollama server does not support JSON Schema format objects; retrying with format='json'")
                        continue
                    if attempt < 2 and "think" in err.lower() and self.supports_think_flag:
                        self.supports_think_flag = False
                        continue
                    if attempt < 2 and r.status_code == 404:
                        try:
                            fallback = await self.resolve_model()
                            if fallback != self.model:
                                log.warning("model %s missing (404); auto-switched to %s", self.model, fallback)
                                self.model = active_model = fallback
                                continue
                        except Exception:
                            pass
                    if attempt < 2 and r.status_code >= 500 and await asyncio.to_thread(fitter.failed, active_model, err):
                        continue
                    if attempt < 2 and r.status_code in (429, 500, 502, 503, 504):
                        await asyncio.sleep(_retry_after_s(r.headers, attempt))
                        continue
                    try:
                        import auto_runtime

                        low_err = err.lower()
                        auto_runtime.ledger.record_run(
                            active_model, category, ok=False,
                            oom=("out of memory" in low_err or ("cuda" in low_err and "memory" in low_err)),
                            error=err[:240],
                        )
                    except Exception:
                        pass
                    raise OllamaError(_friendly_http_error(r.status_code, err))
                data = r.json()
                await asyncio.to_thread(fitter.finished, active_model, data, body.get("options"))
                try:
                    import auto_runtime

                    eval_dur_s = (data.get("eval_duration") or 0) / 1e9
                    eval_count = int(data.get("eval_count") or 0)
                    tok_s = _speed(eval_count, eval_dur_s)
                    load_ms = (data.get("load_duration") or 0) / 1e6
                    auto_runtime.ledger.record_run(
                        active_model, category, ok=True,
                        ttft_ms=(time.perf_counter() - t0) * 1000.0,
                        tokens_per_sec=tok_s,
                        load_ms=load_ms,
                    )
                except Exception:
                    pass
                return data.get("message", {})
            raise OllamaError("chat failed")
        finally:
            self.model = orig_model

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
