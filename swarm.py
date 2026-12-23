"""Agent swarm: one request -> a plan -> several sub-agents working at the same time -> one answer.

* Web sub-agents each drive their own Brave window (dedicated JARVIS profile) over the DevTools
  protocol, so they click and type in parallel without touching the user's mouse or keyboard.
  Each has its own coloured cursor drawn inside its page.
* One desktop sub-agent (computer_use.ComputerAgent) for local apps; it borrows the real
  input, so desktop steps never run two at a time.
* The orchestrator plans with the LLM (JSON), runs independent tasks in parallel and dependent
  ones after their inputs are ready (their results are handed over), then writes one spoken answer
  plus a full report in Documents/JARVIS/reports.
* Anything that publishes, sends, spends or deletes is blocked; agents only read and prepare.
* Several jobs can run at once (each its own plan and agents); every job can be stopped on its own.
* When an agent doesn't know how to do something it looks the steps up online (howto.py) and keeps going.
* The Governor keeps the PC usable: it caps live agents by CPU/RAM/battery, leaves Ollama a free slot for
  the voice conversation, and slows agents down when the machine is busy.
"""
from __future__ import annotations

import asyncio
import difflib
import io
import itertools
import json
import logging
import os
import re
import time
import tempfile
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import psutil
from PIL import Image

import apps
import howto
import net_policy
import skills
from computer_use import BLOCK_NOTE, BLOCKED_TARGET, CHECKOUT_URL, Step, TaskResult
from config import AGENT, DATA_DIR
from core import Status, bus, settings, state
from perception import to_b64_jpeg

log = logging.getLogger("jarvis.swarm")

BRAVE = Path(r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe")
PROFILE = Path(os.environ.get("JARVIS_BROWSER_PROFILE") or DATA_DIR / "browser")  # the agents' signed-in profile
REPORTS = Path.home() / "Documents" / "JARVIS" / "reports"
COLORS = [("Cyan", "#4cc9ff"), ("Magenta", "#ff5cc8"), ("Lime", "#7dff6a"), ("Amber", "#ffb84c"), ("Violet", "#ac8cff"), ("Coral", "#ff8275")]

CURSOR_JS = r"""
// links that open a new tab would leave the agent staring at the old page: keep them in this window
document.addEventListener('click', (e) => {
  const a = e.target && e.target.closest && e.target.closest('a[target]');
  if (a && a.target !== '_self') a.target = '_self';
}, true);
window.__jarvisCursor = (x, y, label, color, click) => {
  let el = document.getElementById('__jarvis_cursor');
  if (!el) {
    el = document.createElement('div');
    el.id = '__jarvis_cursor';
    el.style.cssText = 'position:fixed;left:0;top:0;z-index:2147483647;pointer-events:none;' +
      'transition:transform .26s cubic-bezier(.2,.8,.2,1);';
    el.innerHTML = '<svg width="26" height="30" viewBox="0 0 26 30"><path d="M1 1 L1 22 L6.5 17 L10.5 25.5 L14 24 ' +
      'L10 15.5 L17 15.5 Z" stroke="white" stroke-width="1.6"/></svg><span style="position:absolute;left:22px;' +
      'top:22px;white-space:nowrap;font:600 12px Segoe UI,sans-serif;color:#e8f7ff;background:rgba(12,16,24,.88);' +
      'padding:3px 9px;border-radius:11px;border:1px solid"></span>';
    (document.body || document.documentElement).appendChild(el);
  }
  el.querySelector('path').setAttribute('fill', color);
  el.querySelector('svg').style.filter = 'drop-shadow(0 0 6px ' + color + ')';
  const tag = el.querySelector('span');
  tag.style.borderColor = color;
  tag.textContent = label;
  el.style.transform = 'translate(' + x + 'px,' + y + 'px)';
  if (click) {
    const r = document.createElement('div');
    r.style.cssText = 'position:fixed;z-index:2147483646;pointer-events:none;border-radius:50%;width:12px;' +
      'height:12px;left:' + (x - 6) + 'px;top:' + (y - 6) + 'px;border:2.5px solid ' + color;
    document.documentElement.appendChild(r);
    r.animate([{transform: 'scale(1)', opacity: .9}, {transform: 'scale(5)', opacity: 0}], {duration: 520});
    setTimeout(() => r.remove(), 540);
  }
};
"""
# Hard stop inside every agent page (all frames): a Send / Buy / Pay / Place-order control never receives the
# click, Ctrl+Enter never reaches the page, and payment forms never submit. Mirrors computer_use.SEND_BUY_LABEL.
# Only the user's own teaching window is exempt (window.__jarvisUser).
GUARD_JS = r"""
(() => {
  if (window.__jarvisGuard) return;
  window.__jarvisGuard = true;
  const BAD = /^\W*(send|send (now|email|message|it)|reply( all)?|forward|post|publish|tweet|share|submit order|place (your |the )?order|buy|buy now|buy with\b.*|purchase|complete (purchase|order|checkout)|confirm (purchase|order|payment|and pay)|pay|pay now|pay \S+|checkout|check out|proceed to (checkout|payment)|continue to (checkout|payment)|add to (cart|bag|basket)|subscribe|start (free )?trial|donate|book now|reserve)\b/i;
  const CLICKABLE = 'a,button,[role=button],[role=link],[role=menuitem],[role=option],input[type=submit],input[type=button],input[type=image],label,summary,[onclick],[jsaction],[data-tooltip]';
  const labels = (el) => [el.getAttribute('aria-label'), el.getAttribute('data-tooltip'), el.title, el.value,
                          (el.innerText || '').trim().split('\n')[0]].filter(Boolean).map((s) => String(s).trim());
  const badLabel = (el) => {
    for (let n = el, i = 0; n && n.nodeType === 1 && i < 6; n = n.parentElement, i++) {
      for (const s of labels(n)) if (s.length <= 60 && BAD.test(s)) return s;
      if (n.matches && n.matches(CLICKABLE)) break;
    }
    return '';
  };
  const card = (f) => f && f.querySelector && f.querySelector('input[autocomplete^="cc-"],input[name*="card" i],input[name*="cvc" i],input[name*="cvv" i]');
  const block = (e, why) => {
    e.preventDefault(); e.stopImmediatePropagation(); e.stopPropagation();
    window.__jarvisBlocked = why;
    try { console.warn('[JARVIS] blocked: ' + why); } catch (_) {}
  };
  const user = () => window.__jarvisUser === true;
  for (const t of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click', 'dblclick', 'auxclick', 'touchstart']) {
    window.addEventListener(t, (e) => {
      if (user() || !e.target || !e.target.closest) return;
      const s = badLabel(e.target);
      if (s) block(e, s);
    }, true);
  }
  window.addEventListener('keydown', (e) => {
    if (user()) return;
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) return block(e, 'Ctrl+Enter (send shortcut)');
    if (e.key === 'Enter' || e.key === ' ') {
      const el = document.activeElement;
      const s = el && badLabel(el);
      if (s) return block(e, s);
      const f = el && el.form;
      if (e.key === 'Enter' && f && card(f)) return block(e, 'payment form');
    }
  }, true);
  window.addEventListener('submit', (e) => {
    if (user()) return;
    const f = e.target, s = e.submitter ? badLabel(e.submitter) : '';
    if (s || card(f) || /checkout|payment|purchase|placeorder|\/buy/i.test(f.action || '')) block(e, s || 'payment/checkout form');
  }, true);
})();
"""

MAIL_HOSTS = re.compile(r"^https?://(mail\.google\.com|outlook\.(live|office)\.com|mail\.yahoo\.com|.*\.proton\.me)", re.I)
SAFE_MAIL_KEYS = {"Escape", "PageDown", "PageUp", "ArrowUp", "ArrowDown", "Home", "End", "Tab", "Enter"}
LOGIN_PAGE = re.compile(
    r"^https?://(accounts\.google\.com|workspace\.google\.com/.*gmail|www\.google\.com/gmail/about|login\.live\.com|"
    r"login\.microsoftonline\.com)|/(signin|login|sign-in|log-in)\b", re.I)
HIDE_CURSOR_CSS = "#__jarvis_cursor{display:none !important}"
MAX_JOBS = 3                     # independent requests running side by side
MAX_LOOKUPS = 2                  # online how-to lookups per agent
OLLAMA_SLOTS = int(os.environ.get("OLLAMA_NUM_PARALLEL") or 3)
WEB_SHOT_SIDE = 1024             # agent screenshots: ~35% fewer image tokens than 1280, still readable
BROWSER_IDLE_CLOSE_S = 180       # background browser is shut down after this long without jobs

WEB_ACTIONS = ["click", "double_click", "type", "key", "scroll", "goto", "back", "read_page", "lookup", "share", "wait", "done", "ask_user"]

WEB_PROMPT = """You are one of JARVIS's web bots, working in your own browser window on ONE sub-task as part of a team. Each step you see a screenshot of the page, your log, and the team board (what your teammates found). Reply with JSON for exactly ONE next action.

Coordinates: "x", "y" = centre of the target in the screenshot, normalised 0-1000 (0,0 top-left).

Actions:
- click / double_click: x, y and "target" (short name of what you click).
- type: "text" into a field; give x, y (and "target") to click the field first (its old content is replaced). "enter": true presses Enter after.
- key: "keys" like "enter", "escape", "tab", "pagedown", "control+a".
- scroll: "direction" up or down, "amount" 1-10 (x, y = area to scroll, optional).
- goto: "text" = URL. For research use https://www.google.com/search?q=... For a picture use https://www.google.com/search?udm=2&q=... For a video use https://www.youtube.com/results?search_query=... Stay on Google, Google Images, YouTube, or the user's Google apps. Do not open other links.
- back: browser back.
- read_page: get the page's text when you need exact facts, prices, names or numbers.
- lookup: "text" = what you need to learn, e.g. "how to export a Google Calendar as .ics". Searches the web in the background and gives you step-by-step instructions (shown under "Instructions found online").
- share: "text" = a finding your teammates should know right now (a key fact, a good source, something to avoid). Use sparingly.
- wait: page still loading.
- done: sub-task complete. "summary" = one sentence; "result" = everything the other agents and the user need (facts, numbers, prices, links, what you set up), detailed but compact.
- ask_user: ONLY for a login or personal information only the user knows. "summary" = the question.

Rules:
- "thought": max 15 words. Only click what you can see right now. Dismiss cookie banners and pop-ups inside the page.
- If you don't know how to do something (where a setting is, how a site or tool works), use lookup; never ask the user how to do it. Then follow the instructions you got.
- If an action had no visible effect, or you already tried something twice, change approach.
- You only READ, look things up and prepare. Never send, reply, forward, compose, post, share, buy, delete, archive or change anything that affects other people (those clicks are blocked). Email and messages are read-only: open and read them, never answer them.
- Never type passwords or payment details. If a login page appears, use ask_user ("Please sign in to ... in the agent browser").
- Stay on your sub-task; finish with done as soon as it's achieved. If the answer is already readable in the screenshot (a headline, a price, a temperature), reply done right away with it in "result"; don't click into things just to "fetch" what you can already see.
- References come from Google search, Google Images, or YouTube. Do not open a random result, blog, or converter. A video reference stops at the YouTube watch URL. A picture is saved from the Google Images preview."""

WEB_SCHEMA = {
    "type": "object",
    "properties": {
        "thought": {"type": "string"},
        "action": {"type": "string", "enum": WEB_ACTIONS},
        "x": {"type": "integer"}, "y": {"type": "integer"},
        "target": {"type": "string"}, "text": {"type": "string"}, "enter": {"type": "boolean"},
        "keys": {"type": "string"}, "direction": {"type": "string", "enum": ["up", "down"]}, "amount": {"type": "integer"},
        "summary": {"type": "string"}, "result": {"type": "string"},
    },
    "required": ["thought", "action"],
}

PLAN_PROMPT = """You are JARVIS's orchestrator. Split the user's request into sub-tasks for a team of bots that work AT THE SAME TIME and share findings on a team board.

Bot kinds:
- "web": its own browser (signed in to the user's Google account), any website. Strongly preferred.
- "desktop": controls local Windows apps with the user's real mouse, interrupting them. Only when a local app with no web version is needed.
- "draft": a writer bot (no browser). Writes a document from the other bots' findings: a report, an email/message DRAFT for the user to send themselves, notes, a tracker table, or a "spec" (a brief for a coding agent). Saved as a file in the user's JARVIS workspace.
- "review": a reviewer bot (no browser). Checks a draft for mistakes, gaps and tone; the writer then fixes it once.

The user's apps (web bots use these URLs):
{apps}
{skills}
Bots only read and prepare: they never send, reply, post, share, buy or delete anything. For email: read the inbox (open the important unread emails) and report what needs the user's attention, most urgent first.
Bots look up instructions online by themselves when they don't know how something is done, so plan the task even if you aren't sure of the steps.

Rules:
- Use 1 task if the job is simple or must happen step by step in one place. Split web work only into parts that can truly run in parallel (e.g. compare 3 providers = 3 web tasks; compare 2 products = 2 web tasks, one per product). Use 1 worker for a simple job, 2-3 for a moderate job, and up to {parallel} independent workers for a broad job. Max {plan_limit} tasks including dependent writers/reviewers. Scale by independent work, not urgency alone; important tasks need verification. Use dependencies for handoffs. Never assign duplicate work or concurrent edits to the same resource.
- Keep every web goal small enough for ~15 browser steps: ONE item, ONE site or one search. Never "check several retailers"; say "find the price of X (e.g. via a Google Shopping search)".
- Add a "draft" task only when the user wants something written (a draft, report, brief document, spec or tracker); it depends_on the tasks whose findings it uses. Add a "review" task (depends_on the draft) only for drafts that matter (emails to people, reports, specs).
- Never add a task just to compare or summarise other tasks' results for a spoken answer: you do that yourself.
- A task that needs another task's findings lists it in depends_on; it receives those results automatically.
- role: a short job title for the bot, e.g. "Researcher", "Inbox reader", "Price scout", "Writer", "Reviewer".
- Each goal must be self-contained: include every detail from the request (names, dates, amounts, wording).
- start_url: best first page for web tasks (a search URL is fine), else "".
- skill: name of a taught routine that fits the task, else "".
- doc_type (draft tasks only): report | email | notes | tracker | spec."""

WORKSPACE = Path.home() / "Documents" / "JARVIS" / "workspace"  # shared by every bot: drafts, trackers, specs
DOC_DIRS = {"email": "drafts", "spec": "handoffs", "tracker": "trackers"}

DRAFT_PROMPT = """You are the Writer bot on JARVIS's team. Write the requested document using ONLY the team's findings (never invent facts, numbers, names or links; write [missing: ...] where something is unknown).
Document type: {doc_type}.
- email: a DRAFT the user will send themselves: a "Subject: ..." line, then the body. Tone as the request asks (default: friendly, concise).
- report: markdown; a short summary paragraph first, then sections; cite source links from the findings.
- notes: concise markdown bullet notes.
- tracker: a markdown table, one row per item, columns for the key facts plus "Source".
- spec: a brief for a coding agent: Goal, Context, Requirements (numbered), Acceptance criteria, Out of scope, Open questions.
Reply with the document only."""

REVIEW_PROMPT = """You are the Reviewer bot on JARVIS's team. Check the draft against the request and the findings: invented or wrong facts, items the request asked for that are missing, unclear or wrong tone, formatting. Reply as JSON: verdict "ok" or "revise", and notes = the specific fixes (max 80 words)."""

REVIEW_SCHEMA = {
    "type": "object",
    "properties": {"verdict": {"type": "string", "enum": ["ok", "revise"]}, "notes": {"type": "string"}},
    "required": ["verdict", "notes"],
}

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "kind": {"type": "string", "enum": ["web", "desktop", "draft", "review"]},
                    "role": {"type": "string"},
                    "goal": {"type": "string"},
                    "start_url": {"type": "string"},
                    "skill": {"type": "string"},
                    "doc_type": {"type": "string"},
                    "depends_on": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["id", "kind", "goal"],
            },
        },
    },
    "required": ["tasks"],
}


def _small(img: Image.Image) -> np.ndarray:
    return np.asarray(img.convert("L").resize((400, 250), Image.BILINEAR), dtype=np.int16)


@dataclass
class SubResult:
    id: str
    agent: str
    goal: str
    status: str                 # done | staged | ask_user | failed | stopped
    summary: str
    result: str = ""
    steps: int = 0


@dataclass
class Task:
    id: str
    kind: str
    goal: str
    start_url: str = ""
    depends_on: list[str] = field(default_factory=list)
    role: str = ""
    skill: str = ""
    doc_type: str = ""


@dataclass
class Job:
    id: int
    goal: str
    task: asyncio.Task | None = None
    started: float = field(default_factory=time.time)
    stage: str = "planning"
    control_mode: str = "auto"
    agents: dict[str, str] = field(default_factory=dict)  # agent name -> its sub-task
    origin: dict | None = None    # set for scheduled routines: they run quietly and report to the scheduler
    board: list[tuple[str, str]] = field(default_factory=list)  # team board shared by all bots of the job
    files: list[str] = field(default_factory=list)  # documents the bots wrote
    drafts: dict[str, dict] = field(default_factory=dict)  # draft task id -> {task, ctx, text, path} for revisions

    @property
    def quiet(self) -> bool:
        return self.origin is not None

    def post(self, who: str, text: str) -> None:
        self.board.append((who, text.strip()[:600]))
        bus.emit("team_board", {"job": self.id, "from": who, "text": text.strip()[:200]})

    def board_for(self, me: str, n: int = 5) -> str:
        return "\n".join(f"- {w}: {t}" for w, t in [m for m in self.board if m[0] != me][-n:])


# ------------------------------------------------------------------ load governor
class Governor:
    """Keeps the agent team from overloading the PC.

    * windows: live web agents, capped by free RAM, CPU load and battery (the rest queue up).
    * calls: model requests in flight. Ollama serves OLLAMA_SLOTS at once; one is always left free so
      the voice conversation never waits behind the agents.
    * pace(): extra pause between agent steps while the CPU is busy.
    """

    def __init__(self) -> None:
        self._cond: asyncio.Condition | None = None
        self.used = {"windows": 0, "calls": 0}
        self._cpu, self._ram_gb, self._on_battery, self._t = 0.0, 16.0, False, 0.0
        psutil.cpu_percent(None)

    def _sample(self) -> None:
        if time.monotonic() - self._t < 2.0:
            return
        self._t = time.monotonic()
        self._cpu = psutil.cpu_percent(None)
        self._ram_gb = psutil.virtual_memory().available / 2**30
        try:
            b = psutil.sensors_battery()
            self._on_battery = bool(b and not b.power_plugged)
        except Exception:
            self._on_battery = False

    def limit(self, kind: str) -> int:
        self._sample()
        if kind == "calls":
            return max(1, OLLAMA_SLOTS - 1)
        n = AGENT.max_parallel_tasks
        if self._ram_gb < 3.0 or self._cpu > 90 or self._on_battery:
            n = min(n, 2)
        if self._ram_gb < 1.5:
            n = 1
        return max(1, n)

    def pace(self) -> float:
        self._sample()
        return 1.5 if self._cpu > 85 else 0.0

    def load(self) -> str:
        self._sample()
        return f"cpu {self._cpu:.0f}%, {self._ram_gb:.1f} GB free{', on battery' if self._on_battery else ''}"

    @asynccontextmanager
    async def hold(self, kind: str):
        if self._cond is None:
            self._cond = asyncio.Condition()
        async with self._cond:
            waited = False
            while self.used[kind] >= self.limit(kind):
                if not waited and kind == "windows":
                    log.info("all %d agent slots in use (%s): an agent waits its turn", self.limit(kind), self.load())
                waited = True
                try:  # limits move with the load, so re-check now and then even without a release
                    await asyncio.wait_for(self._cond.wait(), 2.0)
                except asyncio.TimeoutError:
                    pass
            self.used[kind] += 1
        try:
            yield
        finally:
            async with self._cond:
                self.used[kind] -= 1
                self._cond.notify_all()


class GatedClient:
    """The shared Ollama client, but agent requests queue behind the Governor."""

    def __init__(self, client, gov: Governor) -> None:
        self._client, self._gov = client, gov

    async def chat(self, *args, **kwargs) -> dict:
        async with self._gov.hold("calls"):
            return await self._client.chat(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._client, name)


# ------------------------------------------------------------------ browser hub
class BrowserHub:
    """One Brave instance with a dedicated profile; every web agent gets its own tiled window."""

    def __init__(self) -> None:
        self._pw = None
        self.ctx = None
        self.visible = False
        self._lock = asyncio.Lock()
        self._win_lock = asyncio.Lock()
        self.slots: set[int] = set()  # taken window slots (tile position + agent colour), across all jobs
        self._pages = {}             # live visible windows indexed by global slot
        self._profile = PROFILE
        self.recorder = None          # teach mode: callback(source, event) for what the user does in the teaching window
        self.keep_open = 0            # >0 while a user-facing window (teaching) must not be closed

    @staticmethod
    def want_visible() -> bool:
        return settings.agent_browser_visible or settings.agents_watch

    def take_slot(self) -> int:
        slot = next(i for i in itertools.count() if i not in self.slots)
        self.slots.add(slot)
        return slot

    def release_slot(self, slot: int) -> None:
        self.slots.discard(slot)

    async def ensure(self, others_open: bool = False, quiet: bool = False, visible: bool | None = None):
        """quiet: a scheduled routine; runs invisibly unless the user's own agents already have the browser on screen.
        visible: force a mode (teach mode needs a real window)."""
        want = visible if visible is not None else (self.want_visible() and not quiet)
        blocked = net_policy.refuse_program("the agent browser")
        if blocked:
            raise RuntimeError(blocked)
        async with self._lock:
            if self.ctx is not None:
                try:
                    _ = self.ctx.pages
                    if self.visible == want or others_open or self.keep_open or (quiet and self.visible):
                        return self.ctx  # mode changed: switch once no other agent window is open
                    await self.ctx.close()
                except Exception:
                    pass
                self.ctx = None
            from playwright.async_api import async_playwright

            self._pw = self._pw or await async_playwright().start()
            exe = str(BRAVE) if BRAVE.exists() else None
            self.visible = want
            self._profile = PROFILE
            self._pid = None
            size = {} if self.visible else {"viewport": {"width": 1366, "height": 900}}
            launch_options = dict( executable_path=exe, headless=not self.visible,
                no_viewport=self.visible, ignore_default_args=["--enable-automation"],
                args=["--no-first-run", "--no-default-browser-check", "--hide-crash-restore-bubble", "--disable-popup-blocking",
                      "--disable-backgrounding-occluded-windows",
                      "--disable-renderer-backgrounding", "--disable-background-timer-throttling",
                      "--disable-blink-features=AutomationControlled"],
                **size,
            )
            # A second launch against an owned profile can open blank tabs in the
            # existing browser and then exit without a useful lock-error message.
            if self._profile_owner(PROFILE):
                self._profile = self._recovery_directory()
                log.warning("Agent profile already owned; using %s", self._profile)
                bus.emit("toast", "Using a separate agent browser; sign-in may be needed.")
            try:
                self.ctx = await self._pw.chromium.launch_persistent_context(str(self._profile), **launch_options)
            except Exception as exc:
                if self._profile != PROFILE or not any(term in str(exc).lower() for term in (
                    "profile appears to be in use", "processsingleton", "singletonlock",
                    "user data directory is already in use", "profile already in use",
                    "target page, context or browser has been closed",
                )):
                    raise
                self._profile = self._recovery_directory()
                log.warning("Agent browser startup failed; retrying with %s", self._profile)
                bus.emit("toast", "Restarting the agent browser with a separate profile; sign-in may be needed.")
                self.ctx = await self._pw.chromium.launch_persistent_context(str(self._profile), **launch_options)
            await self.ctx.add_init_script(script=GUARD_JS)
            await self.ctx.add_init_script(script=CURSOR_JS)
            from teach import REC_JS

            await self.ctx.expose_binding("__jarvisRec", lambda source, ev: self.recorder and self.recorder(source, ev))
            await self.ctx.add_init_script(script=REC_JS)
            opened_context = self.ctx
            def forget_closed(*_):
                if self.ctx is opened_context:
                    self.ctx = None
            self.ctx.on("close", forget_closed)
            if self.visible:  # Brave may restore tabs from an earlier run; start from one clean window
                for p in self.ctx.pages[1:]:
                    try:
                        await p.close()
                    except Exception:
                        pass
                if self.ctx.pages and self.ctx.pages[0].url not in ("about:blank",):
                    try:
                        await self.ctx.pages[0].goto("about:blank")
                    except Exception:
                        pass
            log.info("agent browser started (%s, %s)", exe or "bundled chromium", "visible" if self.visible else "background")
            return self.ctx

    async def set_visible(self, visible: bool, url: str = "") -> None:
        """Visible mode is for signing in (Gmail etc.); the profile keeps the login for background runs."""
        await self.close()
        if visible:
            ctx = await self.ensure()
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            page._jarvis_used = True  # the user's sign-in window: never minimise or reuse it
            if url:
                await page.goto(url)

    async def new_window(self, slot: int, total: int, quiet: bool = False):
        ctx = await self.ensure(others_open=bool(self.slots - {slot}), quiet=quiet)
        if not self.visible:
            page = await ctx.new_page()
            await self._unheadless(page)
            return page
        async with self._win_lock:  # one at a time, or two agents can end up sharing a window
            # Brave turns CDP "new window" requests into tabs, and a background tab isn't painted (the agent would
            # see a blank page), so each agent gets its own popup window, opened from an idle launcher page.
            launcher = await self._launcher(ctx)
            async with launcher.expect_popup() as info:  # not ctx.expect_page: an agent's own popup could win the race
                await launcher.evaluate("() => { window.open('about:blank', '_blank', 'popup=yes,width=900,height=700'); }")
            page = await info.value
            page._jarvis_used = True
        async with self._win_lock:
            self._pages[slot] = page
            live = sorted((s, p) for s, p in self._pages.items() if not p.is_closed())
            self._pages = dict(live)
            for index, (_, live_page) in enumerate(live):
                await self._place(live_page, index, len(live))
        if not settings.agent_browser_visible and not quiet:
            await asyncio.sleep(0.2)
            await asyncio.to_thread(self.pin_windows, True)
        return page

    async def open_window(self, url: str):
        """A normal-sized window for the user (teach mode), brought to the front without stealing focus."""
        ctx = await self.ensure(others_open=bool(self.slots), visible=True)
        if not self.visible:
            raise RuntimeError("the agent browser is running invisibly for background jobs")
        async with self._win_lock:
            launcher = await self._launcher(ctx)
            async with launcher.expect_popup() as info:
                await launcher.evaluate("() => { window.open('about:blank', '_blank', 'popup=yes,width=1200,height=850'); }")
            page = await info.value
            page._jarvis_used = True
        try:
            import win32api

            L, T, R, B = win32api.GetMonitorInfo(win32api.MonitorFromPoint((0, 0)))["Work"]
            w, h = int((R - L) * 0.7), int((B - T) * 0.85)
            cdp = await ctx.new_cdp_session(page)
            win = await cdp.send("Browser.getWindowForTarget")
            await cdp.send("Browser.setWindowBounds", {"windowId": win["windowId"], "bounds": {"windowState": "normal"}})
            await cdp.send("Browser.setWindowBounds", {"windowId": win["windowId"], "bounds": {
                "left": L + (R - L - w) // 2, "top": T + (B - T - h) // 2, "width": w, "height": h}})
            await cdp.detach()
        except Exception as e:
            log.debug("teach window placement failed: %s", e)
        await page.goto(url, wait_until="domcontentloaded", timeout=25000)
        await asyncio.to_thread(self.pin_windows, True)  # raise it above the user's apps...
        await asyncio.sleep(0.3)
        await asyncio.to_thread(self.pin_windows, False)  # ...but don't keep it pinned
        return page

    @staticmethod
    def _profile_owner(profile: Path) -> int | None:
        wanted = os.path.normcase(os.path.abspath(profile))
        for proc in psutil.process_iter(["name", "cmdline"]):
            try:
                args = proc.info["cmdline"] or []
                if (proc.info["name"] or "").lower() not in {"brave.exe", "chrome.exe", "chromium.exe", "msedge.exe"}:
                    continue
                if any(arg.startswith("--type=") for arg in args):
                    continue
                for i, arg in enumerate(args):
                    value = arg.split("=", 1)[1] if arg.startswith("--user-data-dir=") else (
                        args[i + 1] if arg == "--user-data-dir" and i + 1 < len(args) else "")
                    if value and os.path.normcase(os.path.abspath(value.strip('"'))) == wanted:
                        return proc.pid
            except (psutil.Error, OSError, ValueError):
                continue
        return None

    def _recovery_directory(self) -> Path:
        if not getattr(self, "_recovery_profile", None):
            self._recovery_profile = Path(tempfile.mkdtemp(prefix="billy-browser-"))
        return self._recovery_profile

    def _browser_pid(self) -> int | None:
        if getattr(self, "_pid", None) and psutil.pid_exists(self._pid):
            return self._pid
        profile = str(self._profile).lower()
        for p in psutil.process_iter(["name", "cmdline"]):
            try:
                cmd = " ".join(p.info["cmdline"] or []).lower()
            except (psutil.Error, TypeError):
                continue
            if (p.info["name"] or "").lower() in ("brave.exe", "chrome.exe") and profile in cmd and "--type=" not in cmd:
                self._pid = p.pid
                return p.pid
        return None

    def pin_windows(self, on: bool = True) -> None:
        """Keep the agents' windows above the user's apps while they work, without taking keyboard focus.
        Windows won't let a background process bring its windows to the front any other way."""
        import win32con
        import win32gui
        import win32process

        pid = self._browser_pid()
        if not pid:
            return

        def cb(hwnd, _):
            if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
                return True
            if win32process.GetWindowThreadProcessId(hwnd)[1] != pid or not win32gui.GetWindowText(hwnd):
                return True
            win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST if on else win32con.HWND_NOTOPMOST, 0, 0, 0, 0,
                                  win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE)
            return True

        try:
            win32gui.EnumWindows(cb, None)
        except Exception as e:
            log.debug("pin windows failed: %s", e)

    async def _launcher(self, ctx):
        page = getattr(self, "_launch_page", None)
        if page is None or page.is_closed() or page.context is not ctx:
            page = next((p for p in ctx.pages if not getattr(p, "_jarvis_used", False)), None) or await ctx.new_page()
            page._jarvis_used = True
            self._launch_page = page
            try:
                cdp = await ctx.new_cdp_session(page)
                win = await cdp.send("Browser.getWindowForTarget")
                await cdp.send("Browser.setWindowBounds", {"windowId": win["windowId"], "bounds": {"windowState": "minimized"}})
                await cdp.detach()
            except Exception as e:
                log.debug("couldn't minimise launcher: %s", e)
        return page

    async def _unheadless(self, page) -> None:
        """Background mode must look like the user's normal Brave, or sites answer with CAPTCHAs."""
        try:
            if not getattr(self, "_ua", None):
                self._ua = (await page.evaluate("navigator.userAgent")).replace("HeadlessChrome", "Chrome")
            cdp = await page.context.new_cdp_session(page)
            await cdp.send("Emulation.setUserAgentOverride", {"userAgent": self._ua, "acceptLanguage": "en-US,en"})
        except Exception as e:
            log.debug("UA override failed: %s", e)

    @staticmethod
    async def _place(page, slot: int, total: int) -> None:
        """Tile agent windows on the primary monitor's work area."""
        import win32api

        try:
            monitors = [win32api.GetMonitorInfo(m[0]) for m in win32api.EnumDisplayMonitors()]
            secondary = next((m for m in monitors if not (m.get("Flags", 0) & 1)), None)
            work = (secondary or win32api.GetMonitorInfo(win32api.MonitorFromPoint((0, 0))))["Work"]
            L, T, R, B = work
            if secondary is None:
                L += int((R - L) * 0.45)  # keep the left side free for the user's work
            cols = 1 if total <= 2 else 2
            rows = (total + cols - 1) // cols
            w, h = (R - L) // cols, (B - T) // rows
            c, r = slot % cols, slot // cols
            cdp = await page.context.new_cdp_session(page)
            win = await cdp.send("Browser.getWindowForTarget")
            await cdp.send("Browser.setWindowBounds", {"windowId": win["windowId"], "bounds": {"windowState": "normal"}})
            await cdp.send("Browser.setWindowBounds", {
                "windowId": win["windowId"],
                "bounds": {"left": L + c * w, "top": T + r * h, "width": w, "height": h},
            })
            await cdp.detach()
        except Exception as e:
            log.debug("window placement failed: %s", e)

    async def close(self) -> None:
        try:
            if self.ctx:
                await self.ctx.close()
        finally:
            self.ctx = None
            self._pages.clear()


# ------------------------------------------------------------------ web agent
class WebAgent:
    def __init__(self, name: str, color: str, page, client, task: Task, context: str, gov: Governor,
                 job: Job | None = None) -> None:
        self.name, self.color, self.page, self.client, self.task = name, color, page, client, task
        self.context = context
        self.gov = gov
        self.job = job
        self.label = f"Job {job.id} · {name} {task.role}".strip() if job else f"{name} {task.role}".strip()
        self.skill = skills.get(task.skill) if task.skill else None
        self.steps: list[Step] = []
        self.reads: list[str] = []
        self.guide = ""
        self.lookups = 0
        self._pos = (40, 40)
        page.on("popup", lambda p: asyncio.ensure_future(self._adopt(p)))

    async def _adopt(self, popup) -> None:
        """A script on the page opened a new tab/window: continue there in the agent's own window instead."""
        try:
            await popup.wait_for_load_state("domcontentloaded", timeout=10000)
        except Exception:
            pass
        url = popup.url
        try:
            await popup.close()
        except Exception:
            pass
        if url and url != "about:blank":
            log.info("[%s] page opened %s in a new tab: following it here", self.name, url[:100])
            try:
                await self.page.goto(url, wait_until="domcontentloaded", timeout=25000)
            except Exception as e:
                log.debug("[%s] couldn't follow popup: %s", self.name, e)

    async def _shot(self) -> Image.Image:
        png = await self.page.screenshot(type="jpeg", quality=80, style=HIDE_CURSOR_CSS, timeout=15000)
        return Image.open(io.BytesIO(png)).convert("RGB")

    async def _viewport(self) -> tuple[int, int]:
        w, h = await self.page.evaluate("[window.innerWidth, window.innerHeight]")
        return int(w), int(h)

    async def _cursor(self, x: float, y: float, label: str, click: bool = False) -> None:
        try:
            await self.page.evaluate(
                "([x, y, l, c, k]) => window.__jarvisCursor && window.__jarvisCursor(x, y, l, c, k)",
                [x, y, f"{self.label} \u00b7 {label}"[:60], self.color, click],
            )
        except Exception:
            pass
        self._pos = (x, y)

    async def run(self) -> SubResult:
        t = self.task
        goal = t.goal + (f"\n\nResults from the other agents you can use:\n{self.context}" if self.context else "")
        if self.skill and not t.start_url:
            su = self.skill.get("start_url") or ""
            t.start_url = re.sub(r"(https?://[^/?#]+).*", r"\1/", su) if "{" in su else su  # placeholders: the steps fill them in
        try:
            await self._cursor(*self._pos, "starting\u2026")
            if t.start_url:
                try:
                    await self.page.goto(t.start_url if re.match(r"^\w+://", t.start_url) else "https://" + t.start_url,
                                         wait_until="domcontentloaded", timeout=25000)
                except Exception as e:  # a redirect or slow page isn't fatal; the agent works from what it sees
                    log.info("[%s] start page: %s", self.name, str(e).splitlines()[0][:120])
            from computer_use import ComputerAgent

            no_change = 0
            shot = None
            for n in range(1, AGENT.web_max_steps + 1):
                await asyncio.sleep(0)
                if LOGIN_PAGE.search(self.page.url):
                    return SubResult(t.id, self.name, t.goal, "login", self.page.url, "", n - 1)
                if shot is None:
                    shot = await self._shot()
                before = _small(shot)
                await self._cursor(*self._pos, "thinking\u2026")
                act = await self._decide(goal, shot, n)
                kind = act["action"]
                log.info("[%s] step %d: %s | %s", self.name, n,
                         json.dumps({k: v for k, v in act.items() if k not in ("thought", "result")})[:200], act.get("thought", "")[:120])
                bus.emit("swarm_step", {"agent": self.name, "step": n, "action": kind, "label": act.get("target") or act.get("text") or ""})
                if kind == "done":
                    return SubResult(t.id, self.name, t.goal, "done", act.get("summary") or "Done.", act.get("result") or act.get("summary") or "", n - 1)
                stuck = ""
                if kind == "ask_user":
                    question = act.get("summary") or ""
                    if howto.NEEDS_USER.search(question) or self.lookups >= MAX_LOOKUPS:
                        return SubResult(t.id, self.name, t.goal, "ask_user", question or "I need your input.", "", n - 1)
                    stuck = question  # a how-do-I question: find out online instead of interrupting the user
                elif ComputerAgent._repeating(self.steps, act):
                    if self.lookups >= MAX_LOOKUPS:
                        return SubResult(t.id, self.name, t.goal, "failed", "kept repeating the same action without progress", "", n - 1)
                    stuck = "repeating myself"
                if kind == "share":
                    if self.job and act.get("text"):
                        self.job.post(self.label, act["text"])
                    self.steps.append(Step(n, act, "shared with the team", True))
                    continue
                if kind == "lookup" or stuck:
                    note = await self._lookup(act.get("text") if kind == "lookup" else "", stuck)
                    self.steps.append(Step(n, act if kind == "lookup" else {"action": "lookup", "text": stuck[:60]}, note, True))
                    continue
                note = await self._execute(act)
                note = await self._guard_check(note)
                if note.startswith("STAGED"):
                    return SubResult(t.id, self.name, t.goal, "staged", note[7:].strip(), "", n)
                await asyncio.sleep((0.6 if kind not in {"goto", "back", "wait"} else 1.5) + self.gov.pace())
                try:
                    await self.page.wait_for_load_state("domcontentloaded", timeout=8000)
                except Exception:
                    pass
                shot = await self._shot()  # also the next step's screenshot
                changed = int((np.abs(before - _small(shot)) > 24).sum()) > 20
                no_change = 0 if changed or kind == "read_page" else no_change + 1
                self.steps.append(Step(n, act, note, changed or kind == "read_page"))
                if no_change == 2 and self.lookups < MAX_LOOKUPS:
                    note = await self._lookup("", "my last actions had no effect")
                    self.steps.append(Step(n, {"action": "lookup", "text": "no effect"}, note, True))
                if no_change >= 4:
                    return SubResult(t.id, self.name, t.goal, "failed", "the page stopped responding to my actions", "", n)
            found = await self._salvage(goal)
            if found:
                if self.job:
                    self.job.post(self.label, f"Partial findings: {found[:300]}")
                return SubResult(t.id, self.name, t.goal, "done", f"Partial (ran out of steps): {found[:300]}", found, AGENT.web_max_steps)
            return SubResult(t.id, self.name, t.goal, "failed", f"ran out of steps ({AGENT.web_max_steps})", "", AGENT.web_max_steps)
        except asyncio.CancelledError:
            return SubResult(t.id, self.name, t.goal, "stopped", "stopped", "", len(self.steps))
        except Exception as e:
            log.exception("[%s] crashed", self.name)
            return SubResult(t.id, self.name, t.goal, "failed", f"error: {e}", "", len(self.steps))

    async def _guard_check(self, note: str) -> str:
        """After every action: did the page guard stop a Send/Buy click, or did we land on a checkout page?"""
        try:
            blocked = await self.page.evaluate("() => { const b = window.__jarvisBlocked || ''; window.__jarvisBlocked = ''; return b; }")
        except Exception:
            blocked = ""
        if blocked:
            log.warning("[%s] page guard blocked %r on %s", self.name, blocked, self.page.url[:100])
            return BLOCK_NOTE
        if CHECKOUT_URL.search(self.page.url):
            log.warning("[%s] left checkout/payment page %s", self.name, self.page.url[:100])
            try:
                await self.page.go_back(wait_until="domcontentloaded", timeout=10000)
            except Exception:
                await self.page.goto("about:blank")
            return BLOCK_NOTE
        return note

    async def _salvage(self, goal: str) -> str:
        """Out of steps: hand over whatever was learned instead of nothing."""
        seen = "\n\n".join(self.reads[-3:])
        try:
            seen += "\n\nCurrent page:\n" + (await self.page.evaluate("document.body.innerText"))[:4000]
        except Exception:
            pass
        if len(seen.strip()) < 80:
            return ""
        msg = await self.client.chat(
            [{"role": "system", "content": "Extract only facts relevant to the task from the page text. Plain text, max 120 words. "
                                           "If nothing relevant, reply exactly NOTHING."},
             {"role": "user", "content": f"Task: {goal}\n\nPage text:\n{seen[-7000:]}"}],
            options={"temperature": 0.1, "num_predict": 250},
        )
        text = (msg.get("content") or "").strip()
        return "" if not text or text.upper().startswith("NOTHING") else text

    async def _lookup(self, question: str, stuck: str = "") -> str:
        """Find instructions online without leaving this page (plain HTTP in the background)."""
        self.lookups += 1
        try:
            title = await self.page.title()
        except Exception:
            title = ""
        q = (question or self.task.goal).strip().rstrip("?.")
        if not re.match(r"(?i)(how|what|where|which|why)\b", q):
            q = "how to " + q[0].lower() + q[1:]
        if stuck and title and not question and not re.search(r"search|bing|duckduckgo|google", title, re.I):
            q += f" ({title[:50]})"
        q = q[:180]
        log.info("[%s] looking up instructions%s: %s", self.name, f" (stuck: {stuck[:60]})" if stuck else "", q)
        await self._cursor(*self._pos, "looking up how\u2026")
        bus.emit("swarm_step", {"agent": self.name, "step": len(self.steps) + 1, "action": "lookup", "label": q[:60]})
        guide = await howto.lookup(self.client, q)
        if guide:
            self.guide = f"(for: {q})\n{guide}"
            return "found instructions online; follow them (see 'Instructions found online')"
        return "looked online but found no clear instructions; try a different approach"

    async def _decide(self, goal: str, shot: Image.Image, n: int) -> dict:
        b64 = await asyncio.to_thread(to_b64_jpeg, shot, 80, WEB_SHOT_SIDE)
        log_txt = "\n".join(s.fmt() for s in self.steps[-AGENT.log_steps :]) or "(nothing yet)"
        counts: dict = {}
        for s in self.steps:
            counts[s.sig] = counts.get(s.sig, 0) + 1
        tried = [f"{k[0]} {k[1]!r}" for k, c in counts.items() if c >= 2]
        warn = f"\nWARNING: you already repeated {', '.join(tried)}; change approach.\n" if tried else ""
        reads = "\n\n".join(self.reads[-2:])
        try:
            title, url = await self.page.title(), self.page.url
        except Exception:
            title, url = "", ""
        board = self.job.board_for(self.label) if self.job else ""
        tips = apps.tips_for(url)
        prompt = (
            f"Your sub-task: {goal}\nStep {n} of max {AGENT.web_max_steps}.\nPage: {title} ({url[:120]})\n"
            + (f"App tips: {tips}\n" if tips else "")
            + (f"\n{skills.instructions(self.skill)}\n" if self.skill else "")
            + f"Your log:\n{log_txt}\n{warn}" + (f"\nPage text you read:\n{reads}\n" if reads else "")
            + (f"\nInstructions found online {self.guide}\n" if self.guide else "")
            + (f"\nTeam board:\n{board}\n" if board else "") + "\nNext action as JSON."
        )
        for attempt in range(2):
            msg = await self.client.chat(
                [{"role": "system", "content": WEB_PROMPT}, {"role": "user", "content": prompt, "images": [b64]}],
                options={"temperature": 0.1 + 0.3 * attempt, "num_predict": 400, "repeat_penalty": 1.05, "frequency_penalty": 0.0},
                fmt=WEB_SCHEMA,
            )
            raw = msg.get("content") or ""
            try:
                act = json.loads(raw)
            except json.JSONDecodeError:
                log.info("[%s] unreadable reply (attempt %d, %d chars): %s", self.name, attempt + 1, len(raw), raw[-300:])
                continue
            if act.get("action") in {"click", "double_click"} and ("x" not in act or "y" not in act) and act.get("target"):
                xy = await self._locate(act["target"], b64)
                if xy:
                    act["x"], act["y"] = xy
            if act.get("action") in WEB_ACTIONS and not (act["action"] in {"click", "double_click"} and ("x" not in act or "y" not in act)):
                return act
            log.info("[%s] invalid action (attempt %d): %s", self.name, attempt + 1, raw[:300])
        return {"action": "ask_user", "summary": "I'm not sure what to do next on this page."}

    async def _locate(self, target: str, b64: str) -> tuple[int, int] | None:
        """The model named what to click but gave no coordinates: find it by its text, else by looking."""
        t = target.strip().strip("'\"\u2018\u2019\u201c\u201d")
        vw, vh = await self._viewport()
        for loc in (self.page.get_by_role("link", name=t), self.page.get_by_role("button", name=t), self.page.get_by_text(t)):
            try:
                el = loc.first
                if await el.count() and await el.is_visible():
                    box = await el.bounding_box()
                    if box and 0 <= box["y"] + box["height"] / 2 <= vh:
                        return (int((box["x"] + box["width"] / 2) / vw * 1000), int((box["y"] + box["height"] / 2) / vh * 1000))
            except Exception:
                continue
        try:
            msg = await self.client.chat(
                [{"role": "user", "content": f"Where is this in the screenshot: {t}? Give its centre as x, y normalised 0-1000.",
                  "images": [b64]}],
                options={"temperature": 0.0, "num_predict": 40},
                fmt={"type": "object", "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}}, "required": ["x", "y"]},
            )
            xy = json.loads(msg.get("content") or "{}")
            return int(xy["x"]), int(xy["y"])
        except Exception:
            return None

    async def _execute(self, a: dict) -> str:
        kind, page = a["action"], self.page
        vw, vh = await self._viewport()

        def px(a: dict) -> tuple[float, float]:
            return min(max(a["x"], 0), 1000) / 1000 * vw, min(max(a["y"], 0), 1000) / 1000 * vh

        if kind == "goto":
            url = (a.get("text") or "").strip()
            if not re.match(r"^\w+://", url):
                url = "https://" + url
            if CHECKOUT_URL.search(url):
                return BLOCK_NOTE
            from apps import navigation_block
            blocked = navigation_block(url)
            if blocked:
                return blocked
            await page.goto(url, wait_until="domcontentloaded", timeout=25000)
            return f"opened {url[:80]}"
        if kind == "back":
            await page.go_back(wait_until="domcontentloaded", timeout=15000)
            return "went back"
        if kind == "wait":
            await asyncio.sleep(1.5)
            return "waited"
        if kind == "read_page":
            text = await page.evaluate("document.body ? document.body.innerText : ''")
            text = re.sub(r"\n\s*\n+", "\n", text or "").strip()[:8000]
            self.reads.append(f"[{await page.title()}]\n{text}")
            return f"read {len(text)} chars of page text"
        if kind == "scroll":
            x, y = px(a) if "x" in a and "y" in a else (vw / 2, vh / 2)
            await self._cursor(x, y, "scrolling")
            await page.mouse.move(x, y)
            amount = max(1, min(10, int(a.get("amount") or 4)))
            await page.mouse.wheel(0, (-1 if a.get("direction") == "up" else 1) * amount * 120)
            return f"scrolled {a.get('direction', 'down')}"
        if kind == "key":
            keys = (a.get("keys") or "").strip()
            combo = "+".join(
                {"ctrl": "Control", "control": "Control", "alt": "Alt", "shift": "Shift", "enter": "Enter", "esc": "Escape",
                 "escape": "Escape", "tab": "Tab", "pagedown": "PageDown", "pageup": "PageUp", "backspace": "Backspace",
                 "delete": "Delete", "space": "Space", "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft",
                 "right": "ArrowRight", "home": "Home", "end": "End"}.get(k.lower(), k if len(k) > 1 else k.lower())
                for k in re.split(r"[+\s]+", keys) if k
            )
            if "Control+Enter" in combo or "Meta+Enter" in combo:
                return BLOCK_NOTE
            if MAIL_HOSTS.search(page.url) and combo not in SAFE_MAIL_KEYS:
                return "refused: in email only navigation keys are allowed (reading only)."
            await self._cursor(*self._pos, f"key {combo}")
            await page.keyboard.press(combo)
            return f"pressed {combo}"

        if kind in {"click", "double_click", "type"} and "x" in a and "y" in a:
            x, y = px(a)
            label = a.get("target") or kind
            if BLOCKED_TARGET.search(label):
                return BLOCK_NOTE
            if kind == "type" and MAIL_HOSTS.search(page.url) and "search" not in label.lower():
                return "refused: in email you can only type into the search box (reading only)."
            await self._cursor(x, y, label)
            await asyncio.sleep(0.3)
            await self._cursor(x, y, label, click=True)
            await page.mouse.click(x, y, click_count=2 if kind == "double_click" else 1)
            if kind != "type":
                from apps import navigation_block
                blocked = navigation_block(page.url)
                if blocked:
                    try:
                        await page.go_back(wait_until="domcontentloaded", timeout=15000)
                    except Exception:
                        pass
                    return blocked
                return f"{kind.replace('_', ' ')}ed"
            await page.keyboard.press("Control+a")
        if kind == "type":
            if "x" not in a and MAIL_HOSTS.search(page.url):
                return "refused: in email, click the search box first (reading only)."
            text = a.get("text") or ""
            await self._cursor(*self._pos, "typing")
            await page.keyboard.type(text, delay=12)
            if a.get("enter"):
                await page.keyboard.press("Enter")
            return f"typed {len(text)} chars" + (" + Enter" if a.get("enter") else "")
        return f"unknown action {kind}"


# ------------------------------------------------------------------ orchestrator
class Swarm:
    """Runs agent jobs. Each job = one request -> plan -> sub-agents in parallel -> one spoken answer.
    Up to MAX_JOBS jobs run side by side; the Governor shares the PC between all of their agents."""

    def __init__(self, client, desktop_agent) -> None:
        self.gov = Governor()
        self.client = GatedClient(client, self.gov)
        self.desktop = desktop_agent
        self.desktop.client = self.client
        self.hub = BrowserHub()
        self.jobs: dict[int, Job] = {}
        self._ids = itertools.count(1)
        self.on_finished = None
        self.on_routine_finished = None  # callback(job, status, summary) for scheduled routines
        self._desktop_lock = asyncio.Lock()
        self.loop: asyncio.AbstractEventLoop | None = None
        self._opened_for_login = False
        self._idle_closer: asyncio.Task | None = None
        bus.on("setting:agent_browser_visible", self._on_visible)

    def _on_visible(self, visible: bool) -> None:
        if self.running and not visible:
            return  # applied on the next run; don't pull the browser out from under working agents
        if self.loop:
            asyncio.run_coroutine_threadsafe(
                self.hub.set_visible(visible, "https://mail.google.com/mail/u/0/#inbox" if visible else ""), self.loop
            )

    # ---------------------------------------------------------- public (event-loop side)
    @property
    def running(self) -> bool:
        return bool(self.jobs)

    @property
    def goal(self) -> str:
        return "; ".join(j.goal for j in self.jobs.values())

    def describe(self) -> str:
        if not self.jobs:
            return "No agent jobs are running."
        now = time.time()
        return " | ".join(
            f"job {j.id} ({j.stage}, {int(now - j.started)}s"
            + (f", agents {', '.join(j.agents)}" if j.agents else "") + f"): {j.goal}"
            for j in self.jobs.values()
        )

    def find(self, query: str) -> list[int]:
        """Job ids matching 'all', a job number, or words from a job's goal."""
        q = (query or "").strip().lower()
        if not q or q in {"all", "everything", "every job", "all jobs"}:
            return list(self.jobs)
        nums = [int(n) for n in re.findall(r"\d+", q)]
        if nums and all(n in self.jobs for n in nums):
            return nums
        words = set(re.findall(r"[a-z0-9]{3,}", q)) - {"job", "task", "the", "one", "stop", "cancel", "agent", "agents"}

        def score(j: Job) -> float:
            g = j.goal.lower()
            return sum(w in g for w in words) + difflib.SequenceMatcher(None, q, g).ratio()

        ranked = sorted(self.jobs.values(), key=score, reverse=True)
        return [ranked[0].id] if ranked and score(ranked[0]) >= 1 else []

    def start(self, goal: str, origin: dict | None = None, mode: str = "auto") -> str:
        goal = goal.strip()
        if mode != "desktop":
            blocked = net_policy.refuse_program("a browser agent")
            if blocked:
                return blocked
        for j in self.jobs.values():
            if difflib.SequenceMatcher(None, j.goal.lower(), goal.lower()).ratio() > 0.85:
                return f"Already working on that (job {j.id}: {j.goal}). It reports when done; don't start it again."
        if len(self.jobs) >= MAX_JOBS:
            return (
                f"Not started: {MAX_JOBS} jobs are already running ({self.describe()}). Tell the user and ask which "
                "one to stop first (agent_jobs stop)."
            )
        job = Job(next(self._ids), goal, origin=origin, control_mode=mode)
        self.jobs[job.id] = job
        job.task = asyncio.create_task(self._run(job))
        if settings.agent_browser_visible and self._opened_for_login:
            # the user signed in; once this run is through, go back to working invisibly
            self._opened_for_login = False
            job.task.add_done_callback(lambda _t: settings.set("agent_browser_visible", False))
        if self._idle_closer:
            self._idle_closer.cancel()
        self._publish()
        others = len(self.jobs) - 1
        return (
            f"Job {job.id} started in the background (NOT finished yet)"
            + (f", alongside {others} other job{'s' if others > 1 else ''}" if others else "")
            + f": {goal}. Reply with only a short line like 'On it.' Don't describe any result; you'll report when it's done."
        )

    def cancel(self, job_id: int | None = None) -> bool:
        ids = list(self.jobs) if job_id is None else [job_id]
        hit = False
        for i in ids:
            j = self.jobs.get(i)
            if j and j.task and not j.task.done():
                log.info("stopping job %d: %s", i, j.goal)
                j.task.cancel()
                hit = True
        return hit

    # ---------------------------------------------------------- internals
    def _publish(self) -> None:
        now = time.time()
        bus.emit("jobs", [
            {"id": j.id, "goal": j.goal, "stage": j.stage, "agents": list(j.agents), "secs": int(now - j.started),
             "routine": (j.origin or {}).get("name", "")}
            for j in self.jobs.values()
        ])
        mine = [j for j in self.jobs.values() if not j.quiet]  # scheduled checks don't turn the HUD orange
        agents = sum(len(j.agents) for j in mine)
        if mine and state.status in (Status.IDLE, Status.ACTING):  # never cover listening/speaking
            jobs = f"{len(mine)} jobs, " if len(mine) > 1 else ""
            state.set_status(Status.ACTING, f"{jobs}{agents} agent{'s' if agents != 1 else ''} working" if agents
                             else f"{jobs}planning")

    async def _plan(self, goal: str, mode: str = "auto") -> list[Task]:
        explicit_screen = re.search(
            r"\b(?:take (?:control (?:of|over) )?(?:my|the) (?:screen|computer|desktop)|"
            r"control my (?:screen|computer|desktop)|use my (?:current |existing )?(?:screen|window|browser)|"
            r"on my (?:current )?screen)\b", goal, re.I,
        )
        if mode == "desktop" or (mode == "auto" and explicit_screen):
            return [Task("desktop1", "desktop", goal, role="Screen control")]
        taught = skills.plan_lines()
        system = PLAN_PROMPT.format(
            parallel=AGENT.max_parallel_tasks, plan_limit=AGENT.max_plan_tasks, apps=apps.plan_lines(), skills=f"\nTaught routines (assign one with skill):\n{taught}\n" if taught else ""
        )
        msg = await self.client.chat(
            [{"role": "system", "content": system}, {"role": "user", "content": f"Request: {goal}"}],
            options={"temperature": 0.2, "num_predict": 1600, "repeat_penalty": 1.05, "frequency_penalty": 0.0},
            fmt=PLAN_SCHEMA,
        )
        try:
            raw = json.loads(msg.get("content") or "{}").get("tasks") or []
        except json.JSONDecodeError:
            raw = []
        tasks = []
        for i, r in enumerate(raw[: AGENT.max_plan_tasks]):
            if not r.get("goal"):
                continue
            kind = r.get("kind") if r.get("kind") in ("web", "desktop", "draft", "review") else "web"
            tasks.append(Task(str(r.get("id") or f"t{i + 1}"), kind, r["goal"], r.get("start_url") or "",
                              [str(d) for d in r.get("depends_on") or []], (r.get("role") or "").strip()[:20],
                              r.get("skill") or "", (r.get("doc_type") or "report").lower()))
        ids = {t.id for t in tasks}
        for t in tasks:
            t.depends_on = [d for d in t.depends_on if d in ids and d != t.id]
        kinds = {t.id: t.kind for t in tasks}
        for t in tasks:  # a reviewer needs a draft to review
            if t.kind == "review" and not any(kinds[d] == "draft" for d in t.depends_on):
                drafts = [i for i, k in kinds.items() if k == "draft"]
                t.depends_on = drafts[:1]
        tasks = [t for t in tasks if t.kind != "review" or t.depends_on]
        return tasks or [Task("t1", "web", goal)]

    async def _run(self, job: Job) -> None:
        goal = job.goal
        t0 = time.perf_counter()
        bus.emit("job_start", {"id": job.id, "goal": goal, "quiet": job.quiet})
        results: dict[str, SubResult] = {}
        running: dict[asyncio.Task, Task] = {}
        tasks: list[Task] = []
        status, summary = "failed", "Something went wrong."
        try:
            if not settings.screen_enabled:
                raise RuntimeError("Screen access is off")
            tasks = await self._plan(goal, job.control_mode)
            log.info("job %d plan for %r: %s", job.id, goal,
                     [(t.id, t.kind, t.role, t.goal[:60], t.depends_on) + ((t.skill,) if t.skill else ()) for t in tasks])
            n_web = sum(t.kind == "web" for t in tasks)
            bus.emit("swarm_plan", [{"id": t.id, "kind": t.kind, "role": t.role, "goal": t.goal, "job": job.id} for t in tasks])
            if len(tasks) > 1 and not job.quiet:
                bus.emit("hint", f"\u25b6 Job {job.id}: {len(tasks)} agents \u00b7 " + " \u00b7 ".join(t.goal[:40] for t in tasks))
            job.stage = "working"
            self._publish()
            pending = list(tasks)
            while pending or running:
                for t in list(pending):
                    if all(d in results for d in t.depends_on):
                        pending.remove(t)
                        by_id = {x.id: x for x in tasks}
                        ctx = "\n".join(f"- {by_id[d].role or 'Bot'} (task: {by_id[d].goal[:120]}): {results[d].result or results[d].summary}"
                                        for d in t.depends_on)
                        running[asyncio.create_task(self._run_one(job, t, n_web, ctx))] = t
                if not running:
                    break
                done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                for d in done:
                    t = running.pop(d)
                    try:
                        results[t.id] = d.result()
                    except asyncio.CancelledError:
                        results[t.id] = SubResult(t.id, "agent", t.goal, "stopped", "stopped")
                    except Exception as e:
                        log.exception("job %d sub-task %s crashed", job.id, t.id)
                        results[t.id] = SubResult(t.id, "agent", t.goal, "failed", f"error: {e}")
                    log.info("job %d sub-task %s (%s) %s: %s", job.id, t.id, results[t.id].agent, results[t.id].status,
                             results[t.id].summary[:160])
                    if results[t.id].status == "done" and t.kind == "web":  # hand-off: everyone sees finished work
                        job.post(f"{results[t.id].agent} {t.role}".strip(),
                                 f"[{t.goal[:80]}] {results[t.id].result or results[t.id].summary}")
            job.stage = "writing the answer"
            self._publish()
            status, summary = await self._consolidate(job, tasks, results)
        except asyncio.CancelledError:
            for r in running:
                r.cancel()
            if running:
                await asyncio.gather(*running, return_exceptions=True)  # let windows close before reporting
            status, summary = "stopped", "Stopped."
        except Exception as e:
            log.exception("job %d crashed", job.id)
            status, summary = "failed", f"Something broke while working on it: {e}"
        finally:
            self.jobs.pop(job.id, None)
            bus.emit("job_end", {"id": job.id, "status": status, "quiet": job.quiet})
            self._publish()
            if not self.jobs and not self.hub.keep_open:
                if self.hub.visible and not settings.agent_browser_visible:
                    await self.hub.close()  # watch mode: nothing left on screen once the team is done
                elif self.hub.ctx is not None:
                    self._idle_closer = asyncio.create_task(self._close_when_idle())
        if status == "failed" and not job.quiet:
            from builder import ask_builder
            tried = "\n".join(f"{r.agent}: {r.summary}" for r in results.values())
            if ask_builder(goal, summary, tried):
                summary = "I'm asking the builder how to do this so I can do it next time. " + summary
        log.info("job %d %s in %.1fs: %s", job.id, status, time.perf_counter() - t0, summary)
        if job.quiet and self.on_routine_finished:
            self.on_routine_finished(job, status, summary)
        elif self.on_finished:
            self.on_finished(TaskResult(status, summary, [None] * sum(r.steps for r in results.values())), goal)

    async def _close_when_idle(self) -> None:
        """The background browser holds a few hundred MB; free it when no job needs it for a while."""
        await asyncio.sleep(BROWSER_IDLE_CLOSE_S)
        if not self.jobs and not settings.agent_browser_visible and not self.hub.keep_open:
            log.info("agent browser idle for %ds: closing it", BROWSER_IDLE_CLOSE_S)
            await self.hub.close()

    async def _run_one(self, job: Job, t: Task, n_web: int, ctx: str) -> SubResult:
        if t.kind in ("draft", "review"):
            name = t.role or ("Writer" if t.kind == "draft" else "Reviewer")
            job.agents[name] = t.goal
            self._publish()
            try:
                return await (self._draft(job, t, ctx, name) if t.kind == "draft" else self._review(job, t, ctx, name))
            except asyncio.CancelledError:
                return SubResult(t.id, name, t.goal, "stopped", "stopped")
            finally:
                job.agents.pop(name, None)
                self._publish()
        if t.kind == "desktop":
            async with self._desktop_lock:  # one real mouse: desktop agents of all jobs take turns
                job.agents["Desktop"] = t.goal
                self._publish()
                try:
                    goal = t.goal + (f"\n\nInfo from the other agents:\n{ctx}" if ctx else "")
                    r = await self.desktop._run(goal)
                finally:
                    job.agents.pop("Desktop", None)
                    self._publish()
                return SubResult(t.id, "Desktop", t.goal, r.status, r.summary, r.summary, len(r.steps))
        async with self.gov.hold("windows"):  # queues here while the PC is busy or 4 agents are already out
            slot = self.hub.take_slot()
            name, color = COLORS[slot % len(COLORS)]
            try:
                return await self._web_agent(job, t, ctx, slot, name, color, n_web)
            finally:
                self.hub.release_slot(slot)
                job.agents.pop(name, None)
                self._publish()

    async def _draft(self, job: Job, t: Task, ctx: str, name: str, feedback: str = "") -> SubResult:
        """Writer bot: a document from the team's findings, saved in the shared workspace."""
        prev = job.drafts.get(t.id)
        findings = ctx or "\n".join(f"- {w}: {m}" for w, m in job.board) or "(no findings)"
        user = f"Request: {job.goal}\nYour task: {t.goal}\n\nTeam findings:\n{findings}"
        if prev and feedback:
            user += f"\n\nYour previous draft:\n{prev['text']}\n\nReviewer's fixes to make:\n{feedback}\nWrite the corrected document."
        msg = await self.client.chat(
            [{"role": "system", "content": DRAFT_PROMPT.format(doc_type=t.doc_type)}, {"role": "user", "content": user[:14000]}],
            options={"temperature": 0.4, "num_predict": 1400},
        )
        text = (msg.get("content") or "").strip()
        if not text:
            return SubResult(t.id, name, t.goal, "failed", "the writer produced nothing")
        path = Path(prev["path"]) if prev else (
            WORKSPACE / DOC_DIRS.get(t.doc_type, "docs")
            / f"{time.strftime('%Y-%m-%d_%H%M')}_{re.sub(r'[^a-z0-9]+', '-', t.goal.lower())[:48].strip('-')}.md"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")
        job.drafts[t.id] = {"task": t, "ctx": ctx, "text": text, "path": str(path), "name": name}
        if str(path) not in job.files:
            job.files.append(str(path))
        log.info("[%s] %s %s (%d chars)", name, "revised" if feedback else "wrote", path, len(text))
        job.post(name, f"{'Revised' if feedback else 'Wrote'} the {t.doc_type} draft: {path.name}")
        return SubResult(t.id, name, t.goal, "done", f"Wrote a {t.doc_type} draft: {path.name}",
                         f"File: {path}\n\n{text[:1800]}", 1)

    async def _review(self, job: Job, t: Task, ctx: str, name: str) -> SubResult:
        """Reviewer bot: checks the draft it depends on; the writer fixes it once if needed."""
        draft = next((job.drafts[d] for d in t.depends_on if d in job.drafts), None)
        if not draft:
            return SubResult(t.id, name, t.goal, "failed", "there was no draft to review")
        findings = draft["ctx"] or "\n".join(f"- {w}: {m}" for w, m in job.board)
        msg = await self.client.chat(
            [{"role": "system", "content": REVIEW_PROMPT},
             {"role": "user", "content": f"Request: {job.goal}\nReview focus: {t.goal}\n\nFindings:\n{findings}\n\n"
                                         f"Draft ({draft['task'].doc_type}):\n{draft['text']}"[:14000]}],
            options={"temperature": 0.1, "num_predict": 260}, fmt=REVIEW_SCHEMA,
        )
        try:
            verdict = json.loads(msg.get("content") or "{}")
        except json.JSONDecodeError:
            verdict = {"verdict": "ok", "notes": ""}
        notes = (verdict.get("notes") or "").strip()
        log.info("[%s] verdict %s: %s", name, verdict.get("verdict"), notes[:200])
        job.post(name, f"Review: {verdict.get('verdict')} \u2013 {notes}")
        if verdict.get("verdict") == "revise" and notes:
            job.agents[draft["name"]] = "revising"
            self._publish()
            try:
                await self._draft(job, draft["task"], draft["ctx"], draft["name"], feedback=notes)
            finally:
                job.agents.pop(draft["name"], None)
            return SubResult(t.id, name, t.goal, "done", f"Asked for fixes ({notes[:80]}); the writer revised the draft.",
                             f"Review notes: {notes}", 1)
        return SubResult(t.id, name, t.goal, "done", "The draft checks out.", f"Review notes: {notes}", 1)

    async def _web_agent(self, job: Job, t: Task, ctx: str, slot: int, name: str, color: str, n_web: int) -> SubResult:
        try:
            total = min(n_web, self.gov.limit("windows"))
            page = await self.hub.new_window(slot, max(1, total), quiet=job.quiet)
        except Exception as e:
            log.exception("[%s] couldn't open a window", name)
            return SubResult(t.id, name, t.goal, "failed", f"couldn't open a browser window: {e}", "", 0)
        job.agents[name] = t.goal
        self._publish()
        agent = WebAgent(name, color, page, self.client, t, ctx, self.gov, job)
        me = asyncio.current_task()
        tidying = False

        def closed_by_user(_page) -> None:  # closing an agent's window stops just that agent
            if not tidying and me and not me.done():
                log.info("[%s] window closed by the user: stopping it", name)
                me.cancel()

        page.on("close", closed_by_user)
        result = None
        try:
            result = await agent.run()
            return result
        finally:
            tidying = True
            if self.hub.visible and not settings.agent_browser_visible:
                # watch mode: let the user see the finish, then tidy the window away
                if result is not None and not page.is_closed() and result.status != "stopped":
                    await agent._cursor(*agent._pos, "\u2714 done" if result.status == "done" else f"\u2716 {result.status}")
                    await asyncio.sleep(3)
                try:
                    await page.close()
                except Exception:
                    pass
            elif not self.hub.visible:
                try:
                    await page.close()
                except Exception:
                    pass

    async def _consolidate(self, job: Job, tasks: list[Task], results: dict[str, SubResult]) -> tuple[str, str]:
        goal = job.goal
        rs = [results[t.id] for t in tasks if t.id in results]
        logins = [r for r in rs if r.status == "login"]
        if logins:
            url = logins[0].summary
            site = re.sub(r"^https?://([^/]+).*", r"\1", url)
            if job.quiet:  # a scheduled check never pops a window up on its own
                return "login", f"needs you to sign in to {site} in the agent browser"
            self._opened_for_login = True
            settings.set("agent_browser_visible", True)
            return "ask_user", (
                f"I need you to sign in once. I've opened my agent browser at {site}: sign in there, then say "
                "'try again'. After that I'll stay signed in and work in the background."
            )
        statuses = {r.status for r in rs}
        status = "done" if statuses <= {"done"} else ("ask_user" if statuses & {"ask_user", "staged"} else "failed")
        body = "\n\n".join(f"[{r.agent} agent, {r.status}] Task: {r.goal}\nSummary: {r.summary}\nResult: {r.result}" for r in rs)
        msg = await self.client.chat(
            [
                {"role": "system", "content": (
                    "You are JARVIS reporting back by voice after your agents worked on the user's request. Max 60 words, "
                    "plain spoken sentences, no markdown or lists: the answer or outcome first (key facts, numbers, the "
                    "best option and why, or the user's priorities in order), then only if needed one short note on what "
                    "an agent couldn't do or needs from the user. Never offer to send, post or buy anything. Use ONLY facts "
                    "written in the agent reports below; never fill gaps from your own knowledge. If an agent failed or got "
                    "stuck, say plainly that you couldn't get that part. Don't mention the agents or that things went "
                    "fine; just give the answer.")},
                {"role": "user", "content": f"Request: {goal}\n\nAgent reports:\n{body}"},
            ],
            options={"temperature": 0.3, "num_predict": 220},
        )
        spoken = (msg.get("content") or "").strip() or "; ".join(r.summary for r in rs)
        if job.files:
            names = ", ".join(Path(f).name for f in job.files)
            spoken += f" The draft is saved in your JARVIS workspace ({names})."
            if any(Path(f).parent.name == "handoffs" for f in job.files) and not job.quiet:
                await asyncio.to_thread(open_in_cursor, [f for f in job.files if Path(f).parent.name == "handoffs"][0])
        try:
            REPORTS.mkdir(parents=True, exist_ok=True)
            slug = re.sub(r"[^\w]+", "-", goal.lower())[:50].strip("-")
            path = REPORTS / f"{time.strftime('%Y-%m-%d_%H%M')}_{slug}.md"
            board = "\n".join(f"- **{w}**: {m}" for w, m in job.board)
            files = "\n".join(f"- {f}" for f in job.files)
            path.write_text(f"# {goal}\n\n{spoken}\n\n## Agent reports\n\n{body}\n"
                            + (f"\n## Team board\n\n{board}\n" if board else "") + (f"\n## Files\n\n{files}\n" if files else ""),
                            encoding="utf-8")
            log.info("report saved: %s", path)
        except Exception as e:
            log.warning("report not saved: %s", e)
        return status, spoken


def open_in_cursor(path: str) -> None:
    """Coding hand-off: open the spec in Cursor so the user can give it to a coding agent."""
    import shutil
    import subprocess

    exe = shutil.which("cursor") or shutil.which("code")
    if exe:
        subprocess.Popen([exe, path], creationflags=subprocess.CREATE_NO_WINDOW)
        log.info("opened hand-off spec in %s: %s", Path(exe).stem, path)
