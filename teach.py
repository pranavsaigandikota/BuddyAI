"""Teach mode: the user shows JARVIS a browser workflow once; it becomes a reusable skill.

JARVIS opens a window of the agents' browser (same signed-in profile) and records what the user does
there: pages opened, what was clicked (by its visible label), what was typed into which field, Enter.
Password and payment fields are never recorded. When the user says "done teaching" (or closes the
window), the model turns the recording into a named skill with inputs and steps (skills.py); agents
and routines then follow it whenever the planner assigns it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time

import skills
from core import bus

log = logging.getLogger("jarvis.teach")

REC_JS = r"""
(() => {
  if (window.__jarvisRecOn) return;
  window.__jarvisRecOn = true;
  const send = (e) => { try { if (window.__jarvisRec) window.__jarvisRec(e); } catch (_) {} };
  const clean = (s) => (s || '').trim().replace(/\s+/g, ' ').slice(0, 80);
  const secret = (el) => el.type === 'password' ||
    /cc-|card|cvc|cvv|ssn|pass|otp|one-time|security/i.test((el.autocomplete || '') + ' ' + (el.name || '') + ' ' + (el.id || ''));
  const fieldName = (el) => {
    if (!el) return '';
    const lab = el.labels && el.labels[0] ? el.labels[0].innerText : '';
    return clean(lab || el.getAttribute('aria-label') || el.placeholder || el.name || el.title || el.tagName.toLowerCase());
  };
  const what = (el) => {
    const t = (el && el.closest && el.closest('a,button,[role=button],[role=link],[role=tab],[role=menuitem],[role=option],' +
      '[role=checkbox],input,select,textarea,label,summary,[onclick]')) || el;
    if (!t || !t.tagName) return {};
    return {tag: t.tagName.toLowerCase(), role: t.getAttribute('role') || '',
            label: clean(t.getAttribute('aria-label') || t.innerText || t.value || t.title || t.alt || t.placeholder || t.name),
            href: (t.href && typeof t.href === 'string') ? t.href.slice(0, 200) : ''};
  };
  const typed = (el) => {
    if (!el || !('value' in el) || el.tagName === 'BUTTON') return;
    send({type: el.tagName === 'SELECT' ? 'select' : 'type', field: fieldName(el),
          value: secret(el) ? '[secret, not recorded]' : String(el.value).slice(0, 200)});
  };
  document.addEventListener('click', (e) => send({type: 'click', ...what(e.target)}), true);
  document.addEventListener('change', (e) => typed(e.target), true);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { typed(e.target); send({type: 'key', key: 'Enter', field: fieldName(e.target)}); }
  }, true);
})();
"""

SKILL_PROMPT = """Turn this recording of the user doing something in a web browser into a reusable routine that a browser agent can follow later.
{hint}Reply as JSON:
- name: short name (3-6 words) for what it accomplishes
- description: one sentence, what it does and what it returns
- inputs: names of the values that should change per run (e.g. "search term", "date"); [] if none. What the user typed into a search box is usually an input unless the skill's name fixes it.
- start_url: the best first URL (prefer a direct URL from the recording over clicking through menus)
- steps: imperative steps for the agent, referencing visible labels in quotes, using {{input name}} placeholders for the inputs; skip accidental clicks and dead ends; end with what to read/report.
  SHORTCUT: if a recorded URL already contains what the user typed or chose (e.g. ...?query=python&sort=byPopularity), replace the clicking/typing steps with one step 'Go to <that URL>' (with the {{input}} placeholder in place of the typed value): it's faster and more reliable than clicking.

The skill must stop BEFORE anything that sends, replies, posts, buys, pays, orders or books: drop those steps and end with "Stop here; the user does the final step themselves." (JARVIS is read-only and is blocked from those buttons anyway.)
Never include passwords. If a step only signs in, write "If a sign-in page appears, stop and ask the user to sign in"."""

SKILL_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"}, "description": {"type": "string"},
        "inputs": {"type": "array", "items": {"type": "string"}},
        "start_url": {"type": "string"}, "steps": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["name", "description", "inputs", "start_url", "steps"],
}


class Teacher:
    def __init__(self, swarm, client, notify) -> None:
        self.swarm, self.client, self.notify = swarm, client, notify
        self.active = False
        self.page = None
        self.events: list[dict] = []
        self.name_hint = ""
        self._closing = False

    # ---------------------------------------------------------- public (event-loop side)
    async def start(self, name: str = "", start_url: str = "") -> str:
        if self.active:
            return "I'm already watching; show me the steps, then say 'done teaching'."
        hub = self.swarm.hub
        if hub.ctx is not None and not hub.visible and self.swarm.jobs:
            return "My browser is busy with background jobs right now; ask me to learn this once they finish."
        try:
            self.page = await hub.open_window(start_url or "https://www.google.com")
        except Exception as e:
            log.exception("teach window failed")
            return f"I couldn't open the teaching window: {e}"
        self.active, self.events, self.name_hint, self._closing = True, [], name.strip(), False
        self._t0 = time.time()
        hub.recorder = self._on_event
        hub.keep_open += 1
        self.page.on("framenavigated", lambda f: self._on_nav(f))
        self.page.on("close", lambda _p: None if self._closing else asyncio.ensure_future(self.finish()))
        await self._banner()
        bus.emit("teach_state", True)
        log.info("teaching started%s", f" ({name})" if name else "")
        return ("Teaching window is open (it uses my signed-in agent browser). Do the task there once, step by step; "
                "I'm recording clicks, pages and what you type (never passwords). Say 'done teaching' when finished, "
                "or close the window.")

    async def finish(self, cancel: bool = False) -> str:
        if not self.active:
            return "I'm not in teaching mode."
        self.active = False
        hub = self.swarm.hub
        hub.recorder = None
        hub.keep_open = max(0, hub.keep_open - 1)
        bus.emit("teach_state", False)
        if self.page and not self.page.is_closed():
            self._closing = True
            try:
                await self.page.close()
            except Exception:
                pass
        events = self._compact()
        log.info("teaching finished: %d events%s", len(events), " (cancelled)" if cancel else "")
        if cancel:
            return "Okay, I discarded that recording."
        if not events or (len(events) < 2 and events[0].startswith("opened")):
            return "I didn't see you do anything in the teaching window, so there's nothing to learn."
        skill = await self._summarize(events)
        if not skill:
            return "I couldn't turn that recording into steps. Try again a bit more slowly?"
        skills.save(skill)
        self.notify("New skill", f"Learned '{skill['name']}': {skill['description']}", False)
        inputs = f" It takes: {', '.join(skill['inputs'])}." if skill.get("inputs") else ""
        return f"Learned a new skill, '{skill['name']}': {skill['description']}{inputs} My agents can use it now, also in routines."

    # ---------------------------------------------------------- recording
    def _on_event(self, source, ev: dict) -> None:
        page = source.get("page") if isinstance(source, dict) else getattr(source, "page", None)
        if not self.active or page is not self.page or not isinstance(ev, dict):
            return
        ev["t"] = round(time.time() - self._t0, 1)
        self.events.append(ev)

    def _on_nav(self, frame) -> None:
        if not self.active or frame != self.page.main_frame:
            return
        url = frame.url
        if url and not url.startswith("about:"):
            self.events.append({"type": "goto", "url": url[:200], "t": round(time.time() - self._t0, 1)})
            asyncio.ensure_future(self._banner())

    async def _banner(self) -> None:
        await asyncio.sleep(0.8)
        try:
            await self.page.evaluate(
                "() => (window.__jarvisUser = true) && window.__jarvisCursor && window.__jarvisCursor(14, 14, "
                "'\u25cf JARVIS is learning \u2013 show me, then say \"done teaching\"', '#ff5c5c', false)")
        except Exception:
            pass

    def _compact(self) -> list[str]:
        out: list[str] = []
        last = ""
        for e in self.events:
            k = e.get("type")
            if k == "goto":
                line = f"opened {e['url']}"
            elif k == "click":
                if not e.get("label") and not e.get("href"):
                    continue
                line = f"clicked {e.get('role') or e.get('tag')} \"{e.get('label', '')}\"" + (f" (link to {e['href'][:120]})" if e.get("href") else "")
            elif k in ("type", "select"):
                line = f"{'chose' if k == 'select' else 'typed'} \"{e.get('value', '')}\" in field \"{e.get('field', '')}\""
            elif k == "key":
                line = f"pressed Enter in \"{e.get('field', '')}\""
            else:
                continue
            if line != last:
                out.append(line)
            last = line
        # a click on a link followed by opening that link is one step
        merged: list[str] = []
        for line in out:
            if merged and line.startswith("opened ") and line[7:] in merged[-1]:
                continue
            merged.append(line)
        return merged[:80]

    async def _summarize(self, events: list[str]) -> dict | None:
        rec = "\n".join(f"{i + 1}. {e}" for i, e in enumerate(events))
        hint = f"The user called it: {self.name_hint!r}.\n" if self.name_hint else ""
        try:
            msg = await self.client.chat(
                [{"role": "system", "content": SKILL_PROMPT.format(hint=hint)}, {"role": "user", "content": f"Recording:\n{rec}"}],
                options={"temperature": 0.2, "num_predict": 700}, fmt=SKILL_SCHEMA,
            )
            skill = json.loads(msg.get("content") or "{}")
        except Exception as e:
            log.warning("skill summary failed: %s", e)
            return None
        if not skill.get("name") or not skill.get("steps"):
            return None
        if self.name_hint:
            skill["name"] = self.name_hint
        skill["name"] = re.sub(r"\s+", " ", skill["name"]).strip()[:60]
        skill["recording"] = events
        skill["source"] = "taught"
        return skill
