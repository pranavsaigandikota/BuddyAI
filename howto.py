"""Look up how to do something, invisibly: a plain HTTPS web search plus the top pages, boiled down to steps.

Agents call this when they don't know how to do part of a task, instead of stopping to ask the user.
No browser window, no focus change, no mouse. Google answers scripted requests with a JavaScript wall,
so the search goes through DuckDuckGo's plain-HTML results (Bing as a fallback).
Answers are cached on disk, so the same question never costs a second search.
"""
from __future__ import annotations

import asyncio
import base64
import html
import json
import logging
import re
import ssl
import time
from urllib.parse import parse_qs, quote_plus, urlparse

import httpx

from config import DATA_DIR

log = logging.getLogger("jarvis.howto")

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36"
CACHE = DATA_DIR / "howto_cache.json"
CACHE_DAYS = 30
# Questions only the user can answer; anything else ("how do I...", "where is...") is looked up instead.
NEEDS_USER = re.compile(
    r"sign ?in|log ?in|password|passcode|2fa|two.factor|verif|captcha|one.time|otp\b|payment|card|billing|"
    r"(your|the user'?s?) (name|email|address|phone|account|birthday|preference)|which (account|one|option|of)|"
    r"do you want|would you like|should i|confirm|permission|approve",
    re.I,
)
SKIP_HOSTS = re.compile(r"(youtube\.com|youtu\.be|facebook\.com|instagram\.com|tiktok\.com|pinterest\.|x\.com|twitter\.com)", re.I)

GUIDE_PROMPT = """You turn web pages into instructions for an agent that operates a browser or Windows apps by looking at the screen.
Write the concrete steps to: {q}
- Numbered, at most 8 steps, at most 140 words in total.
- Use the exact names of menus, buttons, settings and URLs from the pages; prefer a direct URL when one exists.
- Only use what the pages say. If they don't explain it, reply exactly: NO GUIDE"""

_cache: dict | None = None
_inflight: dict[str, asyncio.Future] = {}


def _key(q: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", q.lower()).strip()


def _load() -> dict:
    global _cache
    if _cache is None:
        try:
            _cache = json.loads(CACHE.read_text(encoding="utf-8"))
        except Exception:
            _cache = {}
        cutoff = time.time() - CACHE_DAYS * 86400
        _cache = {k: v for k, v in _cache.items() if v.get("t", 0) > cutoff}
    return _cache


def _save() -> None:
    try:
        CACHE.write_text(json.dumps(_cache, indent=1), encoding="utf-8")
    except Exception as e:
        log.debug("howto cache not saved: %s", e)


def _text(page: str) -> str:
    page = re.sub(r"(?is)<(script|style|noscript|svg|nav|footer|header|form)\b.*?</\1>", " ", page)
    page = re.sub(r"(?i)<(br|p|li|h\d|tr|div)\b[^>]*>", "\n", page)
    page = html.unescape(re.sub(r"<[^>]+>", " ", page))
    lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in page.splitlines()]
    return "\n".join(ln for ln in lines if len(ln) > 25)


def _bing_url(href: str) -> str:
    """Bing wraps results in /ck/a?...&u=a1<base64url>; unwrap to the real page."""
    href = html.unescape(href)
    if "bing.com/ck/a" not in href:
        return href
    u = (parse_qs(urlparse(href).query).get("u") or [""])[0]
    if not u.startswith("a1"):
        return ""
    raw = u[2:]
    try:
        return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "ignore")
    except Exception:
        return ""


async def _search(c: httpx.AsyncClient, q: str) -> tuple[list[str], str]:
    try:
        urls, snippets = await _ddg(c, q)
        if urls:
            return urls, snippets
    except Exception as e:
        log.debug("ddg search failed: %s", e)
    return await _bing(c, q)


async def _ddg(c: httpx.AsyncClient, q: str) -> tuple[list[str], str]:
    r = await c.post("https://lite.duckduckgo.com/lite/", data={"q": q, "kl": "us-en"})
    urls, snippets = [], []
    links = re.findall(r"""(?is)<a[^>]+href="(https?://[^"]+)"[^>]*class=['"]result-link['"][^>]*>(.*?)</a>""", r.text)
    snips = [_text("<p>" + s) for s in re.findall(r"""(?is)<td class=['"]result-snippet['"]>(.*?)</td>""", r.text)]
    for i, (href, title) in enumerate(links):
        url = html.unescape(href)
        if SKIP_HOSTS.search(url) or url in urls:
            continue
        urls.append(url)
        snippets.append(f"- {html.unescape(re.sub(r'<[^>]+>', '', title)).strip()}: {snips[i][:300] if i < len(snips) else ''}")
    return urls, "\n".join(snippets[:6])


async def _bing(c: httpx.AsyncClient, q: str) -> tuple[list[str], str]:
    """Fallback. Bing gives scripted clients much weaker results than DuckDuckGo."""
    r = await c.get("https://www.bing.com/search?setlang=en&cc=US&q=" + quote_plus(q))
    urls, snippets = [], []
    for block in re.findall(r'(?is)<li class="b_algo".*?</li>', r.text):
        m = re.search(r'(?is)<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block)
        if not m:
            continue
        url = _bing_url(m.group(1))
        if url.startswith("http") and not SKIP_HOSTS.search(url):
            urls.append(url)
            snip = _text(block)[:300]
            snippets.append(f"- {html.unescape(re.sub(r'<[^>]+>', '', m.group(2)))}: {snip}")
    return urls, "\n".join(snippets[:6])


async def _fetch(c: httpx.AsyncClient, url: str) -> str:
    try:
        r = await c.get(url)
        if r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
            return ""
        return _text(r.text[:600_000])[:3500]
    except Exception:
        return ""


async def lookup(client, question: str) -> str:
    """Steps for ``question`` (e.g. "how to export a Google Calendar as an .ics file"), or "" if nothing useful."""
    key = _key(question)
    if not key:
        return ""
    hit = _load().get(key)
    if hit:
        log.info("how-to (cached): %s", question)
        return hit["guide"]
    if key in _inflight:  # two agents asking the same thing share one search
        return await asyncio.shield(_inflight[key])
    fut = asyncio.get_running_loop().create_future()
    _inflight[key] = fut
    guide = ""
    try:
        t0 = time.perf_counter()
        async with httpx.AsyncClient(
            verify=ssl.create_default_context(),  # Windows certificate store (HTTPS scanners break certifi)
            headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.8"},
            follow_redirects=True, timeout=httpx.Timeout(8.0, connect=5.0),
        ) as c:
            urls, snippets = await _search(c, question)
            pages = [p for p in await asyncio.gather(*(_fetch(c, u) for u in urls[:4])) if len(p) > 300][:3]
        if pages or snippets:
            body = "\n\n".join(f"[Page {i + 1}]\n{p}" for i, p in enumerate(pages)) or ""
            msg = await client.chat(
                [{"role": "system", "content": GUIDE_PROMPT.format(q=question)},
                 {"role": "user", "content": f"Search results:\n{snippets}\n\n{body}"[:12000]}],
                options={"temperature": 0.1, "num_predict": 320},
            )
            guide = re.sub(r"\n*\(?word count:.*$", "", (msg.get("content") or "").strip(), flags=re.I | re.S).strip()
            guide = re.sub(r"(\n\s*)+NO GUIDE\W*$", "", guide, flags=re.I).strip()
            if guide.upper().startswith("NO GUIDE") or len(guide) < 20:
                log.debug("how-to rejected reply: %r", guide[:200])
                guide = ""
        log.info("how-to %r: %d results, %d pages read, %s in %.1fs", question, len(urls), len(pages),
                 "found steps" if guide else "nothing useful", time.perf_counter() - t0)
        if guide:
            _load()[key] = {"q": question, "guide": guide, "t": time.time()}
            _save()
    except Exception as e:
        log.info("how-to lookup failed for %r: %s", question, e)
    finally:
        _inflight.pop(key, None)
        fut.set_result(guide)
    return guide
