"""Computer-use agent: Buddy operates the PC itself, step by step, with its own on-screen cursor.

Loop (one action per step, max ``AGENT.max_steps``):
  screenshot of the work monitor -> qwen3-vl picks ONE action as JSON (coordinates normalised
  0-1000, which Qwen3-VL is trained to ground) -> the ghost cursor glides there -> the action runs
  -> wait for the screen to settle -> repeat until ``done`` / ``ask_user`` / a stop condition.

Clicks go through UI Automation (Invoke/Toggle/Select/Expand) when the element supports it, so
the user's real mouse pointer never moves. Otherwise the real pointer is borrowed for a few
milliseconds and put back. Text and keys need keyboard focus, so typing does bring the target
window to the front.

Stops: Ctrl+Alt+X / "stop" / tray Stop, the step budget, three actions in a row that change
nothing, the same action repeated, or the user actively using mouse/keyboard for 15 s.
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from dataclasses import dataclass, field

import mss
import numpy as np
import pyautogui
import win32api
import win32con
import win32gui
from PIL import Image

import howto
from config import AGENT
from core import Status, bus, settings, state
from perception import to_b64_jpeg

log = logging.getLogger("jarvis.agent")

ACTIONS = ["click", "double_click", "right_click", "type", "key", "scroll", "open_app", "open_url", "focus", "lookup", "wait", "done", "ask_user"]
UIA_PRESSABLE = {
    "ButtonControl", "HyperlinkControl", "MenuItemControl", "TabItemControl", "ListItemControl", "CheckBoxControl",
    "RadioButtonControl", "TreeItemControl", "SplitButtonControl",
}
BROWSER_WORDS = re.compile(r"\b(browser|chrome|google|edge|brave|firefox|opera|vivaldi|arc|web)\b", re.I)
BROWSERS = {"chrome.exe", "msedge.exe", "brave.exe", "firefox.exe", "opera.exe", "vivaldi.exe", "arc.exe"}
# Never clicked, whatever the goal says: Buddy only reads and prepares; anything that reaches other
# people, spends money or destroys data is left to the user. (Model-labelled target.)
_BTN = r"(?: (?:button|icon|link|now|it))?\s*$"
BLOCKED_TARGET = re.compile(
    r"\b(send|reply|reply all|forward|compose|new (message|email|mail|post|tweet)|publish|tweet|invite|"
    r"buy|purchase|pay|checkout|place order|order now|unsubscribe|submit|delete|discard|archive|trash|"
    r"move to (bin|trash)|report spam|mark as (spam|read|unread)|uninstall|format|factory reset|empty|"
    r"sign out|log ?out|rsvp|upvote|add comment|post comment|(accept|decline|join) (the )?(invit\w*|request|meeting))\b"
    rf"|^\s*(post|share|comment|like|follow|subscribe|accept|decline|remove|save){_BTN}",
    re.I,
)
BLOCK_NOTE = ("refused: Buddy never sends, posts, shares, buys, deletes or changes anything that affects other "
              "people; it only reads and prepares. Skip that step and continue, or finish with done.")
# The REAL label of the control under the pointer (DOM text / accessibility name), not the model's description.
# Mirrored in swarm.GUARD_JS for web pages.
SEND_BUY_LABEL = re.compile(
    r"^\W*(send|send (now|email|message|it)|reply( all)?|forward|post|publish|tweet|share|submit order|place (your |the )?order|"
    r"buy|buy now|buy with\b.*|purchase|complete (purchase|order|checkout)|confirm (purchase|order|payment|and pay)|pay|pay now|"
    r"pay \S+|checkout|check out|proceed to (checkout|payment)|continue to (checkout|payment)|add to (cart|bag|basket)|"
    r"subscribe|start (free )?trial|donate|book now|reserve)\b",
    re.I,
)
CHECKOUT_URL = re.compile(
    r"/(checkout|check-out|payment|payments|pay|purchase|placeorder|place-order|buy)(/|\?|#|-|$)|/gp/buy/|/cart/checkout|"
    r"^https?://(pay\.google\.com|www\.paypal\.com/(checkoutnow|webapps|pay)|checkout\.)",
    re.I,
)

OPERATOR_PROMPT = """You are Buddy operating a Windows PC for the user. Each step you see a fresh screenshot plus the log of what you already did. Reply with JSON describing exactly ONE next action.

Coordinates: "x" and "y" are the centre of the target in the screenshot, normalised to 0-1000 (0,0 = top-left, 1000,1000 = bottom-right).

Actions:
- click / double_click / right_click: needs x, y and "target" (short name of what you're clicking).
- type: types "text". Give x, y (and "target") to click into a field first; single-line fields are cleared before typing. Without x, y it types into whatever has focus (e.g. an app you just opened). Set "enter": true to press Enter afterwards.
- key: "keys" like "enter", "esc", "tab", "ctrl+l", "ctrl+t", "alt+left", "win".
- scroll: x, y of the area, "direction" up or down, "amount" 1-10.
- open_app: "text" = app name. open_url: "text" = URL (fastest way to reach a website or search: https://www.google.com/search?q=...).
- focus: "text" = app or window name to bring to the front (when another window covers what you need).
- lookup: "text" = what you need to learn, e.g. "how to turn on dark mode in Excel". Searches the web in the background (nothing changes on screen) and gives you steps under "Instructions found online".
- wait: the screen is still loading.
- done: the goal is achieved (or found). "summary" = one short spoken sentence with the result.
- ask_user: ONLY for information only the user knows (a password, a choice between their own things). Never to ask how to do something: use lookup.
You only read, look things up and prepare. Never send, reply, post, share, buy, delete or change anything that affects other people (those clicks are blocked); stop with done and tell the user what's ready instead.

Rules:
- "thought": max 15 words.
- First make sure the right app is in front: focus it (by its name from the open-windows list), open_app, or open_url. For web lookups go straight to open_url with a search URL.
- Look at the screenshot carefully; only click things you can actually see right now. Prefer keyboard shortcuts and open_url when they are faster.
- When the user explicitly asks to use the mouse or cursor, use visible pointer actions instead of replacing the request with shell commands or shortcuts. You already have desktop control; do not look for a control button in Buddy.
- If a setting's desired value is missing (for example, a display aspect ratio), ask the user which value before changing it.
- The goal is an instruction for you to execute. For weather or any public web lookup, open the search URL as your first action. Never paste a screen-control command into a chat or another assistant.
- To start a program use open_app (not the Run dialog or Start menu).
- If an action had no visible effect, or you already tried something twice, use a different approach (or lookup).
- Only touch what the goal needs. Never close, minimise, save or change other windows; if one is in the way, use focus to bring the right window forward. Closing pop-ups/banners inside the page you're working in is fine.
- For any reference, use only Google search, Google Images, or YouTube. Do not open other links from the results.
- For a picture, open the Google Images preview and right-click the displayed image. Choose Save image as, select a distinct local filename in Downloads, and confirm with Enter in the Windows file dialog. Report the full saved path after the browser confirms the download.
- For a video, open YouTube search or the watch URL only. Do not click Download and do not leave YouTube. Report the watch URL. The local save turns that URL into an MP4 or MP3.
- Never interact with the Buddy panel. Never type passwords or guess personal data.
- Stop with done as soon as the goal is met; don't do extra things the user didn't ask for."""

ACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "thought": {"type": "string", "description": "One short sentence: what you see and why this action."},
        "action": {"type": "string", "enum": ACTIONS},
        "x": {"type": "integer"},
        "y": {"type": "integer"},
        "target": {"type": "string"},
        "text": {"type": "string"},
        "enter": {"type": "boolean"},
        "keys": {"type": "string"},
        "direction": {"type": "string", "enum": ["up", "down"]},
        "amount": {"type": "integer"},
        "summary": {"type": "string"},
    },
    "required": ["thought", "action"],
}

BLOCKED_KEYS = [{"win", "l"}, {"alt", "f4"}, {"ctrl", "alt", "delete"}, {"ctrl", "w"}, {"ctrl", "enter"},
                {"alt", "s"}, {"ctrl", "shift", "m"}]  # Ctrl+Enter / Alt+S send mail in Outlook, Gmail, Teams


def _small(img: Image.Image) -> np.ndarray:
    return np.asarray(img.convert("L").resize((480, 270), Image.BILINEAR), dtype=np.int16)


def _changed_px(a: np.ndarray, b: np.ndarray) -> int:
    """Pixels that changed noticeably at 1/4 scale. A typed word is ~100+, a blinking caret ~5."""
    return int((np.abs(a - b) > 24).sum())


# ------------------------------------------------------------------ low-level input
class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ki", _KEYBDINPUT), ("pad", ctypes.c_byte * 32)]

    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def _send_unicode(text: str) -> None:
    """Type any text exactly (no Shift/keyboard-layout issues, clipboard untouched)."""
    KEYEVENTF_UNICODE, KEYEVENTF_KEYUP, INPUT_KEYBOARD = 0x0004, 0x0002, 1
    for ch in text.replace("\r\n", "\n"):
        if ch == "\n":
            pyautogui.press("enter")
            continue
        units = ch.encode("utf-16-le")
        for i in range(0, len(units), 2):
            code = int.from_bytes(units[i : i + 2], "little")
            events = (_INPUT * 2)()
            for j, flags in enumerate((KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)):
                events[j].type = INPUT_KEYBOARD
                events[j].ki = _KEYBDINPUT(0, code, flags, 0, 0)
            ctypes.windll.user32.SendInput(2, events, ctypes.sizeof(_INPUT))
        time.sleep(0.004)
class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def _ms_since_input() -> int:
    info = _LASTINPUTINFO(cbSize=ctypes.sizeof(_LASTINPUTINFO))
    ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info))
    return (ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF


def _root_window(x: int, y: int) -> int:
    hwnd = win32gui.WindowFromPoint((x, y))
    return win32gui.GetAncestor(hwnd, win32con.GA_ROOT) if hwnd else 0


def _focus(hwnd: int) -> None:
    if not hwnd or win32gui.GetForegroundWindow() == hwnd:
        return
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
        win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
        win32gui.SetForegroundWindow(hwnd)
        time.sleep(0.12)
    except Exception as e:
        log.debug("focus failed: %s", e)


@dataclass
class Step:
    n: int
    action: dict
    note: str
    changed: bool = True

    def fmt(self) -> str:
        # No coordinates here: the model would copy stale positions instead of reading the new screenshot.
        a = self.action
        what = a.get("text") or a.get("keys") or a.get("target") or a.get("direction") or ""
        into = f" into {a['target']!r}" if a["action"] == "type" and a.get("target") else ""
        effect = "" if self.changed else " -> NO visible change"
        return f"{self.n}. {a['action']} {what!r}{into}: {self.note}{effect}"

    @property
    def sig(self) -> tuple:
        a = self.action
        return (a["action"], (a.get("text") or a.get("keys") or a.get("target") or "").lower())


@dataclass
class Monitor:
    left: int
    top: int
    width: int
    height: int

    def to_px(self, x: float, y: float) -> tuple[int, int]:
        x, y = min(max(x, 0), 1000), min(max(y, 0), 1000)
        return self.left + round(x / 1000 * (self.width - 1)), self.top + round(y / 1000 * (self.height - 1))


@dataclass
class TaskResult:
    status: str               # done | ask_user | stopped | failed
    summary: str
    steps: list[Step] = field(default_factory=list)


# ------------------------------------------------------------------ agent
class ComputerAgent:
    def __init__(self, client, perception, memory, pc_sync) -> None:
        self.client = client
        self.perception = perception
        self.memory = memory
        self._pc_sync = pc_sync          # ActionEngine._pc_sync for open_app / open_url
        self.task: asyncio.Task | None = None
        self.goal = ""
        self._exec = ThreadPoolExecutor(1, thread_name_prefix="agent-io", initializer=self._init_com)
        self._last_inject = 0.0
        self._target_hwnd = 0
        self._cursor: tuple[int, int] | None = None
        self.on_finished = None          # callback(TaskResult, goal)

    @staticmethod
    def _init_com() -> None:
        import comtypes

        comtypes.CoInitializeEx()

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    # ---------------------------------------------------------- public (event-loop side)
    def start(self, goal: str) -> str:
        if not settings.screen_enabled:
            return "Screen access is turned off, so I can't operate the PC. Turn Screen awareness on first."
        if self.running:
            return f"Already working on: {self.goal}. Say stop to cancel it first."
        self.goal = goal.strip()
        self.task = asyncio.create_task(self._run(self.goal))
        return (
            f"Task started in the background (NOT finished yet): {self.goal}. Reply with only a short line like "
            "'On it.' Don't describe any result; you'll report when it's done."
        )

    def cancel(self, reason: str = "stopped") -> bool:
        if self.running:
            self._cancel_reason = reason
            self.task.cancel()
            return True
        return False

    # ---------------------------------------------------------- loop
    async def _run(self, goal: str) -> TaskResult:
        self._cancel_reason = "stopped"
        steps: list[Step] = []
        mon = await asyncio.to_thread(self._pick_monitor)
        self._target_hwnd = self.perception.work_window.hwnd
        self._engaged = False  # typing needs the agent to have clicked/opened/focused something first
        self._cursor = None
        self._guide = ""
        lookups = 0
        bus.emit("agent_start", {"goal": goal})
        log.info("task started: %s", goal)
        t0 = time.perf_counter()
        result: TaskResult
        try:
            no_change = 0
            for n in range(1, AGENT.max_steps + 1):
                self.memory.preempt()
                state.set_status(Status.ACTING, f"step {n}: looking")
                shot = await asyncio.to_thread(self._screenshot, mon)
                before = _small(shot)
                t_step = time.perf_counter()
                act = await self._decide(goal, steps, shot, n)
                t_decide = time.perf_counter() - t_step
                kind = act["action"]
                log.info("step %d (%.1fs): %s | %s", n, t_decide, json.dumps({k: v for k, v in act.items() if k != "thought"})[:220], act.get("thought", "")[:160])

                if kind == "done":
                    result = TaskResult("done", act.get("summary") or "Done.", steps)
                    break
                repeated_url = kind == "open_url" and any(
                    step.action.get("action") == "open_url"
                    and step.action.get("text", "").rstrip("/") == act.get("text", "").rstrip("/")
                    for step in steps
                )
                if repeated_url:
                    attempts = sum(step.note == "Page already opened; inspect it before choosing a different action."
                                   for step in steps)
                    if attempts:
                        result = self._stuck("I kept returning to a page I had already opened, so I stopped without completing the task.", steps)
                        break
                    steps.append(Step(n, act, "Page already opened; inspect it before choosing a different action.", False))
                    continue
                stuck = ""
                if kind == "ask_user":
                    question = act.get("summary") or ""
                    if howto.NEEDS_USER.search(question) or lookups >= 2:
                        result = TaskResult("ask_user", question or "How should I continue?", steps)
                        break
                    stuck = question  # a how-do-I question: look it up instead of interrupting the user
                elif self._repeating(steps, act):
                    if lookups >= 2:
                        result = self._stuck("I kept trying the same thing without progress, so I stopped.", steps)
                        break
                    stuck = "repeating myself"
                if kind == "lookup" or stuck:
                    lookups += 1
                    q = (act.get("text") if kind == "lookup" else "") or goal
                    q = q if re.match(r"(?i)(how|what|where|which|why)\b", q) else "how to " + q
                    state.set_status(Status.ACTING, "looking up how to do it")
                    log.info("looking up instructions%s: %s", f" (stuck: {stuck[:60]})" if stuck else "", q[:180])
                    found = await howto.lookup(self.client, q[:180])
                    if found:
                        self._guide = f"(for: {q[:180]})\n{found}"
                    note = "found instructions online; follow them" if found else "found no clear instructions online; try another way"
                    steps.append(Step(n, act if kind == "lookup" else {"action": "lookup", "text": stuck[:60]}, note, True))
                    continue

                label = act.get("target") or act.get("text") or act.get("keys") or kind
                state.set_status(Status.ACTING, f"step {n}: {kind} {label}"[:60])
                await self._wait_for_user_idle()
                if kind in {"click", "double_click", "right_click"} and BLOCKED_TARGET.search(act.get("target") or ""):
                    note = BLOCK_NOTE
                else:
                    note = await asyncio.get_running_loop().run_in_executor(self._exec, self._execute, act, mon)
                after = await self._settle(mon, 2.5 if kind in {"open_app", "open_url", "wait"} else 1.2)
                self._follow_foreground()
                changed = _changed_px(before, after) > AGENT.change_min_pixels
                no_change = 0 if changed or note.startswith("refused") else no_change + 1
                steps.append(Step(n, act, note, changed))
                log.info("   -> %s (%s, step total %.1fs)", note[:120], "changed" if changed else "no change", time.perf_counter() - t_step)
                if no_change >= 3:
                    result = self._stuck("The last few actions didn't change anything on screen, so I stopped.", steps)
                    break
            else:
                result = self._stuck(f"I hit my limit of {AGENT.max_steps} steps before finishing.", steps)
        except asyncio.CancelledError:
            result = TaskResult("stopped", "Stopped." if self._cancel_reason == "stopped" else self._cancel_reason, steps)
        except Exception as e:
            log.exception("task crashed")
            result = self._stuck(f"Something broke while working on it: {e}", steps)
        finally:
            bus.emit("agent_end", None)
        log.info("task %s after %d steps in %.1fs: %s", result.status, len(result.steps), time.perf_counter() - t0, result.summary)
        if self.on_finished:
            self.on_finished(result, goal)
        return result

    def _stuck(self, summary: str, steps: list[Step]) -> TaskResult:
        return TaskResult("failed", summary, steps)

    async def _decide(self, goal: str, steps: list[Step], shot: Image.Image, n: int) -> dict:
        b64 = await asyncio.to_thread(to_b64_jpeg, shot, 80, AGENT.screenshot_max_side)
        log_txt = "\n".join(s.fmt() for s in steps[-AGENT.log_steps :]) or "(nothing yet)"
        fg = self.perception.screen.foreground()
        warn = ""
        counts: dict[tuple, int] = {}
        for s in steps:
            counts[s.sig] = counts.get(s.sig, 0) + 1
        tried = [f"{k[0]} {k[1]!r}" for k, c in counts.items() if c >= 2]
        if tried:
            warn = f"\nWARNING: you already repeated {', '.join(tried)}; it isn't working. Do something different.\n"
        from actions_mcp import _visible_windows

        wins = await asyncio.to_thread(_visible_windows)
        win_list = "\n".join(f"- {p.removesuffix('.exe')}: {t[:60]}" for _h, t, p in wins[:10])
        prompt = (
            f"Goal: {goal}\nStep {n} of max {AGENT.max_steps}.\nForeground window: {fg.describe()}\n"
            f"Open windows (front to back; use these names with focus):\n{win_list}\n"
            f"What you did so far:\n{log_txt}\n{warn}"
            + (f"\nInstructions found online {self._guide}\n" if getattr(self, "_guide", "") else "") + "\nNext action as JSON."
        )
        for attempt in range(2):
            msg = await self.client.chat(
                [{"role": "system", "content": OPERATOR_PROMPT}, {"role": "user", "content": prompt, "images": [b64]}],
                options={"temperature": 0.1 + 0.3 * attempt, "num_predict": 220, "repeat_penalty": 1.05, "frequency_penalty": 0.0},
                fmt=ACTION_SCHEMA,
            )
            try:
                act = json.loads(msg.get("content") or "")
            except json.JSONDecodeError:
                continue
            if act.get("action") not in ACTIONS:
                continue
            if act["action"] in {"click", "double_click", "right_click", "scroll"} and not ("x" in act and "y" in act):
                continue
            return act
        return {"action": "ask_user", "thought": "unparseable", "summary": "I got confused about the next step. What should I do?"}

    @staticmethod
    def _repeating(steps: list[Step], act: dict) -> bool:
        """Same action 3x in a row, or the same thing tried 4+ times overall (e.g. an A-B-A-B cycle)."""
        sig = Step(0, act, "").sig
        if act["action"] == "scroll":
            return len(steps) >= 6 and all(s.sig == sig for s in steps[-6:])
        recent = [s.sig for s in steps[-3:]]
        return (len(recent) == 3 and all(r == sig for r in recent)) or sum(s.sig == sig for s in steps) >= 4

    async def _wait_for_user_idle(self) -> None:
        """Don't fight the user for mouse/keyboard: input we didn't inject means they're busy."""
        waited = 0.0
        while _ms_since_input() < 700 and time.time() - self._last_inject > 1.0:
            if waited == 0.0:
                bus.emit("hint", "You're using the PC \u2013 I'll continue when you pause.")
            if waited > AGENT.user_busy_timeout_s:
                self._cancel_reason = "You were using the PC, so I stopped the task."
                raise asyncio.CancelledError
            await asyncio.sleep(0.3)
            waited += 0.3

    async def _settle(self, mon: Monitor, max_wait: float) -> np.ndarray:
        await asyncio.sleep(0.35)
        prev = _small(await asyncio.to_thread(self._screenshot, mon))
        t_end = time.time() + max_wait
        while time.time() < t_end:
            await asyncio.sleep(0.3)
            cur = _small(await asyncio.to_thread(self._screenshot, mon))
            if _changed_px(prev, cur) <= AGENT.change_min_pixels:
                return cur
            prev = cur
        return prev

    # ---------------------------------------------------------- screen
    def _pick_monitor(self) -> Monitor:
        with mss.mss() as sct:
            mons = sct.monitors[1:]
        hwnd = self.perception.work_window.hwnd
        if hwnd:
            try:
                l, t, r, b = win32gui.GetWindowRect(hwnd)
                cx, cy = (l + r) // 2, (t + b) // 2
                for m in mons:
                    if m["left"] <= cx < m["left"] + m["width"] and m["top"] <= cy < m["top"] + m["height"]:
                        return Monitor(m["left"], m["top"], m["width"], m["height"])
            except Exception:
                pass
        m = mons[0]
        return Monitor(m["left"], m["top"], m["width"], m["height"])

    @staticmethod
    def _screenshot(mon: Monitor) -> Image.Image:
        with mss.mss() as sct:
            shot = sct.grab({"left": mon.left, "top": mon.top, "width": mon.width, "height": mon.height})
        return Image.frombytes("RGB", shot.size, shot.rgb)

    # ---------------------------------------------------------- actuation (agent-io thread, COM initialised)
    def _glide(self, px: int, py: int, label: str) -> None:
        bus.emit("agent_cursor", {"x": px, "y": py, "label": label, "from": self._cursor})
        self._cursor = (px, py)
        time.sleep(AGENT.glide_ms / 1000 + 0.05)

    def _execute(self, a: dict, mon: Monitor) -> str:
        from safety_gate import Provenance, gate
        kind = a["action"]
        if kind != "wait":
            allowed, reason, _ = gate.authorize_sync(
                f"desktop_{kind}", a, user_text=self.goal or "desktop_task",
                provenance=Provenance.TRUSTED_USER, source="desktop_agent"
            )
            if not allowed:
                return f"blocked: {reason}"
        if kind == "type" and re.match(
            r"\s*(?:hey[\s,]+(?:buddy|jarvis)|(?:please\s+)?take control of (?:my|the|your|the user.s) screen)\b",
            a.get("text") or "", re.I,
        ) and not re.search(r"\b(?:type|write|transcribe|quote)\b", self.goal, re.I):
            return "refused: execute the screen-control instruction directly; for web searches use open_url"
        if kind == "wait":
            time.sleep(1.5)
            return "waited"
        if kind in {"open_app", "open_url", "focus"}:
            text = (a.get("text") or "").strip()
            if not text:
                return "no target given"
            if kind == "open_url":
                from apps import navigation_block
                blocked = navigation_block(text)
                if blocked:
                    return blocked
            note = self._pc_sync(kind, text, {}) if kind != "focus" else ""
            hwnd = self._wait_for_window(text, kind)
            if hwnd:
                _focus(hwnd)
                self._target_hwnd = hwnd
                self._engaged = True
                return (note + f" Brought '{win32gui.GetWindowText(hwnd)[:50]}' to the front.").strip()
            return note or f"no window matching {text!r}"

        if kind in {"click", "double_click", "right_click", "scroll"} or (kind == "type" and "x" in a):
            px, py = mon.to_px(a["x"], a["y"])
            if self._is_own_window(px, py):
                return "refused: that's the Buddy panel"
            refusal = self._risky_click(px, py, a)
            if refusal:
                return refusal
            self._glide(px, py, a.get("target") or kind.replace("_", " "))
            self._target_hwnd = _root_window(px, py) or self._target_hwnd
            self._engaged = True

            if kind == "type" and not a.get("enter") and self._uia_set_value(px, py, a.get("text") or ""):
                bus.emit("agent_click", {"x": px, "y": py})
                return "entered text (accessibility; system keyboard untouched)"
            if kind == "scroll":
                amount = max(1, min(10, int(a.get("amount") or 3)))
                self._borrow_mouse(px, py, lambda: pyautogui.scroll((amount if a.get("direction") == "up" else -amount) * 120))
                return f"scrolled {a.get('direction', 'down')}"
            if kind == "click" and self._uia_click(px, py):
                bus.emit("agent_click", {"x": px, "y": py})
                return "clicked (accessibility)"
            button = "right" if kind == "right_click" else "left"
            clicks = 2 if kind == "double_click" else 1
            self._borrow_mouse(px, py, lambda: pyautogui.click(px, py, clicks=clicks, interval=0.08, button=button))
            bus.emit("agent_click", {"x": px, "y": py})
            if kind != "type":
                return f"{kind.replace('_', ' ')}ed"

        if kind in {"type", "key"} and "x" not in a and not self._engaged:
            return "refused: nothing is selected yet. Click into the field first, or open/focus the right app."
        self._engaged = True

        if kind == "type":
            text = a.get("text") or ""
            _focus(self._target_hwnd)
            if "x" in a and self._single_line_field(*mon.to_px(a["x"], a["y"])):
                pyautogui.hotkey("ctrl", "a")
            self._type(text)
            if a.get("enter"):
                pyautogui.press("enter")
            self._last_inject = time.time()
            return f"typed {len(text)} chars" + (" + Enter" if a.get("enter") else "")

        if kind == "key":
            keys = [k.strip().lower() for k in re.split(r"[+\s]+", a.get("keys") or "") if k.strip()]
            keys = ["win" if k in {"windows", "super", "cmd"} else "esc" if k == "escape" else k for k in keys]
            if not keys or any(k not in pyautogui.KEYBOARD_KEYS for k in keys):
                return f"unknown keys {a.get('keys')!r}"
            if any(b <= set(keys) for b in BLOCKED_KEYS):
                return "refused: that shortcut can close or lock things; ask the user instead"
            if {"ctrl", "s"} <= set(keys) and not re.search(r"\bsav", self.goal, re.I):
                return "refused: saving isn't part of the goal"
            _focus(self._target_hwnd)
            pyautogui.hotkey(*keys)
            self._last_inject = time.time()
            return f"pressed {'+'.join(keys)}"
        return f"unknown action {kind}"

    def _risky_click(self, px: int, py: int, a: dict) -> str:
        goal = self.goal.lower()
        hwnd = _root_window(px, py)
        if hwnd:
            l, t, r, _b = win32gui.GetWindowRect(hwnd)
            # The caption buttons (minimise / maximise / close) live in the window's top-right corner.
            if py - t < 46 and r - px < 150 and not re.search(r"\b(close|minimi|maximi|quit|exit)", goal):
                return "refused: that's a window's minimise/maximise/close button and the goal doesn't ask for that. Use focus instead."
        if a.get("action") != "scroll" and self._real_label_blocked(px, py):
            return BLOCK_NOTE
        return ""

    @staticmethod
    def _real_label_blocked(px: int, py: int) -> bool:
        """Ask Windows what is really under the pointer; a Send/Buy/Pay button is never clicked."""
        try:
            import uiautomation as auto

            ctrl = auto.ControlFromPoint(px, py)
            for _ in range(3):  # the text, its button, the button's group
                if not ctrl:
                    break
                name = (ctrl.Name or "").strip()
                if name and len(name) <= 60 and SEND_BUY_LABEL.search(name):
                    log.warning("blocked click on %r (%s)", name, ctrl.ControlTypeName)
                    return True
                if ctrl.ControlTypeName in {"ButtonControl", "HyperlinkControl", "MenuItemControl", "SplitButtonControl"}:
                    break
                ctrl = ctrl.GetParentControl()
        except Exception:
            pass
        return False

    @staticmethod
    def _wait_for_window(name: str, kind: str, timeout: float = 4.0) -> int:
        """After open_url/open_app/focus: the window to work in (browser for URLs, else by name)."""
        from actions_mcp import _find_window, _visible_windows

        end = time.time() + (timeout if kind != "focus" else 0)
        if ":" in name and kind == "focus":  # "brave: Page title" as copied from the window list
            proc, _, title = name.partition(":")
            name = title.strip() if _find_window(title.strip()) else proc.strip()
        while True:
            hwnd = 0 if kind == "open_url" else (_find_window(name) or 0)
            if not hwnd and (kind == "open_url" or BROWSER_WORDS.search(name)):
                wins = [h for h, _t, p in _visible_windows() if p.lower() in BROWSERS]
                hwnd = wins[0] if wins else 0
            if hwnd or time.time() >= end:
                return hwnd
            time.sleep(0.3)

    @staticmethod
    def _is_own_window(px: int, py: int) -> bool:
        import os

        import win32process

        hwnd = _root_window(px, py)
        try:
            return bool(hwnd) and win32process.GetWindowThreadProcessId(hwnd)[1] == os.getpid()
        except Exception:
            return False

    def _uia_click(self, px: int, py: int) -> bool:
        """Press the element under (px, py) without touching the real mouse, if it supports that."""
        if not AGENT.prefer_accessibility_clicks:
            return False
        try:
            import uiautomation as auto

            ctrl = auto.ControlFromPoint(px, py)
            if not ctrl or ctrl.ControlTypeName in {"EditControl", "ComboBoxControl", "DocumentControl"}:
                return False  # text entry needs real focus and a caret
            for _ in range(3):
                if not ctrl:
                    return False
                if ctrl.ControlTypeName not in UIA_PRESSABLE:
                    ctrl = ctrl.GetParentControl()
                    continue
                r = ctrl.BoundingRectangle
                if not (r.left <= px <= r.right and r.top <= py <= r.bottom) or r.width() > 900:
                    return False
                for get, call in (
                    ("GetInvokePattern", "Invoke"), ("GetTogglePattern", "Toggle"),
                    ("GetSelectionItemPattern", "Select"), ("GetExpandCollapsePattern", None),
                ):
                    try:
                        pat = getattr(ctrl, get)()
                    except Exception:
                        pat = None
                    if not pat:
                        continue
                    if call is None:
                        (pat.Collapse if pat.ExpandCollapseState == 1 else pat.Expand)()
                    else:
                        getattr(pat, call)()
                    log.debug("uia %s on %s %r", call or "expand", ctrl.ControlTypeName, ctrl.Name)
                    return True
                ctrl = ctrl.GetParentControl()
        except Exception as e:
            log.debug("uia click failed: %s", e)
        return False

    @staticmethod
    def _uia_set_value(px: int, py: int, text: str) -> bool:
        """Set a supported edit field directly without focus, clipboard, or keystrokes."""
        if not AGENT.prefer_accessibility_clicks:
            return False
        try:
            import uiautomation as auto
            ctrl = auto.ControlFromPoint(px, py)
            if not ctrl or ctrl.ControlTypeName != "EditControl" or ctrl.IsPassword:
                return False
            pattern = ctrl.GetValuePattern()
            if not pattern or pattern.IsReadOnly:
                return False
            pattern.SetValue(text)
            return True
        except Exception as exc:
            log.debug("uia text entry unavailable: %s", exc)
            return False

    @staticmethod
    def _single_line_field(px: int, py: int) -> bool:
        """Search boxes, address bars, form inputs: replace their content instead of appending to it."""
        try:
            import uiautomation as auto

            ctrl = auto.ControlFromPoint(px, py)
            r = ctrl.BoundingRectangle
            return ctrl.ControlTypeName in {"EditControl", "ComboBoxControl"} and r.height() < 70
        except Exception:
            return False

    def _follow_foreground(self) -> None:
        import os

        import win32process

        hwnd = win32gui.GetForegroundWindow()
        try:
            if hwnd and win32process.GetWindowThreadProcessId(hwnd)[1] != os.getpid():
                self._target_hwnd = hwnd
        except Exception:
            pass

    def _borrow_mouse(self, px: int, py: int, act) -> None:
        """Use the real pointer for one action and put it back where the user left it."""
        home = win32api.GetCursorPos()
        try:
            win32api.SetCursorPos((px, py))
            time.sleep(0.03)
            act()
        finally:
            time.sleep(0.04)
            win32api.SetCursorPos(home)
            self._last_inject = time.time()

    @staticmethod
    def _type(text: str) -> None:
        if len(text) <= 300:
            _send_unicode(text)
            return
        from actions_mcp import _clip_get, _clip_set

        saved = _clip_get()
        _clip_set(text)
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.25)
        _clip_set(saved)
