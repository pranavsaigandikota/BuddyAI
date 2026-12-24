"""Optional free cloud brain (any OpenAI-compatible API), off until the user adds a key.

Speaks Ollama's chat format on both sides so callers don't change: messages and tools go in as Ollama sends
them, and chunks come back shaped like Ollama's /api/chat stream. Requests with images never go to the cloud,
and any cloud failure before the first word falls back to the local model.
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import AsyncIterator, Iterator

import httpx

import net_policy
from config import DATA_DIR, LLM

log = logging.getLogger("jarvis.cloud")
CLOUD_FILE = DATA_DIR / "cloud.json"


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    base_url: str
    model: str
    signup_url: str
    key_hint: str


PROVIDERS: tuple[Provider, ...] = (
    Provider("nvidia", "NVIDIA (free)", "https://integrate.api.nvidia.com/v1",
             "nvidia/nemotron-3.5-lightning-30b-a3b", "https://build.nvidia.com", "nvapi-…"),
    Provider("openrouter", "OpenRouter (free models)", "https://openrouter.ai/api/v1",
             "nvidia/nemotron-3.5-lightning:free", "https://openrouter.ai/keys", "sk-or-…"),
    Provider("gemini", "Google Gemini (free tier)", "https://generativelanguage.googleapis.com/v1beta/openai",
             "gemini-3.8-flash", "https://aistudio.google.com/apikey", "AIza…"),
    Provider("custom", "Other OpenAI-compatible service", "", "", "", "API key"),
)


class CloudError(RuntimeError):
    pass


def provider(pid: str) -> Provider:
    return next((p for p in PROVIDERS if p.id == pid), PROVIDERS[0])


def settings() -> dict:
    try:
        cfg = json.loads(CLOUD_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    p = provider(cfg.get("provider", "nvidia"))
    return {
        "enabled": bool(cfg.get("enabled", False)),
        "provider": p.id,
        "api_key": cfg.get("api_key", ""),
        "model": cfg.get("model") or p.model,
        "base_url": (cfg.get("base_url") or p.base_url).rstrip("/"),
    }


def save(**changes) -> dict:
    cfg = settings()
    if "provider" in changes and changes["provider"] != cfg["provider"]:
        p = provider(changes["provider"])
        cfg.update(model=p.model, base_url=p.base_url)
    cfg.update(changes)
    CLOUD_FILE.parent.mkdir(parents=True, exist_ok=True)
    CLOUD_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg


def active() -> bool:
    from modes import mode_manager

    if net_policy.offline() or not mode_manager.policy().network_cloud_allowed:
        return False
    cfg = settings()
    return cfg["enabled"] and bool(cfg["api_key"] and cfg["base_url"] and cfg["model"])


def label() -> str:
    cfg = settings()
    return f"{cfg['model']} (cloud)"


def _has_images(messages: list[dict]) -> bool:
    return any(m.get("images") for m in messages)


# ---------------------------------------------------------------- format conversion
def _to_openai(messages: list[dict]) -> list[dict]:
    out: list[dict] = []
    pending: list[str] = []
    for m in messages:
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls"):
            calls = []
            for i, c in enumerate(m["tool_calls"]):
                fn = c.get("function") or {}
                args = fn.get("arguments")
                cid = f"call_{len(out)}_{i}"
                pending.append(cid)
                calls.append({"id": cid, "type": "function", "function": {
                    "name": fn.get("name", ""),
                    "arguments": args if isinstance(args, str) else json.dumps(args or {})}})
            out.append({"role": "assistant", "content": m.get("content") or "", "tool_calls": calls})
        elif role == "tool":
            content = str(m.get("content", ""))
            if pending:
                out.append({"role": "tool", "tool_call_id": pending.pop(0), "content": content})
            else:
                out.append({"role": "user", "content": f"Tool result ({m.get('tool_name', 'tool')}):\n{content}"})
        elif role in ("system", "user", "assistant"):
            out.append({"role": role, "content": m.get("content") or ""})
    return out


def _body(messages: list[dict], tools: list[dict] | None, options: dict | None) -> dict:
    cfg = settings()
    opts = options or {}
    body = {"model": cfg["model"], "messages": _to_openai(messages), "stream": True,
            "temperature": opts.get("temperature", LLM.temperature)}
    if opts.get("num_predict"):
        body["max_tokens"] = opts["num_predict"]
    if tools:
        body["tools"] = tools
    return body


class _Assembler:
    """Turns OpenAI SSE deltas into Ollama-shaped chunks."""

    def __init__(self) -> None:
        self.calls: dict[int, dict] = {}
        self.finish = ""

    def feed(self, line: str) -> dict | None:
        line = line.strip()
        if not line.startswith("data:"):
            return None
        data = line[5:].strip()
        if data == "[DONE]":
            return None
        try:
            evt = json.loads(data)
        except ValueError:
            return None
        if evt.get("error"):
            raise CloudError(str(evt["error"])[:300])
        choice = (evt.get("choices") or [{}])[0]
        delta = choice.get("delta") or {}
        self.finish = choice.get("finish_reason") or self.finish
        for tc in delta.get("tool_calls") or []:
            slot = self.calls.setdefault(tc.get("index", len(self.calls)), {"name": "", "arguments": ""})
            fn = tc.get("function") or {}
            slot["name"] += fn.get("name") or ""
            slot["arguments"] += fn.get("arguments") or ""
        text = delta.get("content") or ""
        return {"message": {"role": "assistant", "content": text}, "done": False} if text else None

    def final(self) -> dict:
        calls = []
        for _, c in sorted(self.calls.items()):
            try:
                args = json.loads(c["arguments"] or "{}")
            except ValueError:
                args = {}
            calls.append({"function": {"name": c["name"], "arguments": args}})
        msg = {"role": "assistant", "content": ""}
        if calls:
            msg["tool_calls"] = calls
        return {"message": msg, "done": True, "done_reason": "length" if self.finish == "length" else "stop"}


def _request_parts(messages, tools, options) -> tuple[str, dict, dict]:
    cfg = settings()
    headers = {"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"}
    return f"{cfg['base_url']}/chat/completions", headers, _body(messages, tools, options)


def _status_error(code: int, text: str) -> CloudError:
    if code in (401, 403):
        return CloudError("The cloud API key was rejected.")
    if code == 429:
        return CloudError("The free cloud limit is used up for now.")
    return CloudError(f"Cloud error {code}: {text[:200]}")


def stream(messages: list[dict], tools: list[dict] | None = None, options: dict | None = None) -> Iterator[dict]:
    """Blocking stream of Ollama-shaped chunks from the cloud. Raises CloudError on failure."""
    url, headers, body = _request_parts(messages, tools, options)
    asm = _Assembler()
    try:
        with httpx.Client(timeout=httpx.Timeout(120.0, connect=10.0)) as c:
            with c.stream("POST", url, headers=headers, json=body) as r:
                if r.status_code != 200:
                    raise _status_error(r.status_code, r.read().decode(errors="replace"))
                for line in r.iter_lines():
                    chunk = asm.feed(line)
                    if chunk:
                        yield chunk
    except httpx.HTTPError as e:
        log.warning("cloud request failed: %s", e)
        raise CloudError("Couldn't reach the cloud brain.") from e
    yield asm.final()


async def astream(messages: list[dict], tools: list[dict] | None = None,
                  options: dict | None = None) -> AsyncIterator[dict]:
    url, headers, body = _request_parts(messages, tools, options)
    asm = _Assembler()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0)) as c:
            async with c.stream("POST", url, headers=headers, json=body) as r:
                if r.status_code != 200:
                    raise _status_error(r.status_code, (await r.aread()).decode(errors="replace"))
                async for line in r.aiter_lines():
                    chunk = asm.feed(line)
                    if chunk:
                        yield chunk
    except httpx.HTTPError as e:
        log.warning("cloud request failed: %s", e)
        raise CloudError("Couldn't reach the cloud brain.") from e
    yield asm.final()


class ReplyError(RuntimeError):
    """Ollama is running but could not turn the model's reply into an answer, for example because of a malformed tool call."""


def _reason(raw: bytes) -> str:
    try:
        return str(json.loads(raw).get("error") or "")[:300]
    except (ValueError, AttributeError):
        return raw.decode("utf-8", "replace")[:300]


def _local_stream(body: dict) -> Iterator[dict]:
    """Ollama's reply. If the engine stops before the first word, repair the placement and ask again."""
    from fit import fitter

    net_policy.check_model(body.get("model"))
    model = str(body.get("model") or "")
    for attempt in range(3):
        sent, started = fitter.apply(body), False
        try:
            for chunk in _local_once(sent):
                msg = chunk.get("message") or {}
                started = started or bool(msg.get("content") or msg.get("tool_calls") or msg.get("thinking"))
                yield chunk
                if chunk.get("done"):
                    fitter.finished(model, chunk, sent.get("options"))
            return
        except (ReplyError, ConnectionResetError) as e:
            again = fitter.failed(model, str(e))
            if started or not again or attempt == 2:
                raise e if isinstance(e, ReplyError) else ReplyError(str(e)) from e
            log.warning("the engine did not answer (%s); trying again", e)


def _local_once(body: dict) -> Iterator[dict]:
    req = urllib.request.Request(f"{LLM.host.rstrip('/')}/api/chat", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        resp = urllib.request.urlopen(req, timeout=300)
    except urllib.error.HTTPError as e:
        why = _reason(e.read()) or f"HTTP {e.code}"
        raise (ReplyError if e.code >= 500 else RuntimeError)(why) from e
    with resp:
        for line in resp:
            if line.strip():
                chunk = json.loads(line)
                if chunk.get("error"):
                    raise ReplyError(str(chunk["error"])[:300])
                yield chunk


def chat_stream(body: dict, use_cloud: bool) -> Iterator[dict]:
    """Ollama /api/chat body in, Ollama-shaped chunks out. Cloud first when asked; local if the cloud fails
    before saying anything. A {"fallback": reason} chunk marks the switch."""
    if use_cloud and not _has_images(body.get("messages", [])):
        started = False
        try:
            for chunk in stream(body["messages"], body.get("tools"), body.get("options")):
                started = True
                yield chunk
            return
        except CloudError as e:
            if started:
                raise
            log.warning("cloud brain failed, using local model: %s", e)
            yield {"fallback": str(e)}
    yield from _local_stream(body)


def test() -> str:
    """One tiny request. Returns "" when it works, else a plain error."""
    try:
        text = "".join((c.get("message") or {}).get("content", "")
                       for c in stream([{"role": "user", "content": "Reply with just: ok"}], options={"num_predict": 20}))
        return "" if text.strip() else "The cloud brain answered with nothing. Try another model."
    except CloudError as e:
        return str(e)
