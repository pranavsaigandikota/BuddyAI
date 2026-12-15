"""PC action tools with OpenAI/Ollama function schemas and an MCP-style export.

Design rules:
* Every tool returns a short plain-text result the model can speak from.
* Anything that edits files makes a ``.jarvis.bak`` backup and only writes under
  ``ACTIONS.write_roots``. Shell commands pass a destructive-command blocklist.
* Typing/pasting goes to the user's *work window* (last focused non-JARVIS window),
  so talking to the HUD never redirects edits into the HUD itself.

``python actions_mcp.py --schemas`` prints the MCP tool list as JSON.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import pyautogui
import win32api
import win32clipboard
import win32con
import win32gui
import win32process
import psutil

from config import ACTIONS, MEMORY
from core import Status, bus, state

log = logging.getLogger("jarvis.actions")
pyautogui.FAILSAFE = True  # slam the mouse into a screen corner to abort GUI automation
pyautogui.PAUSE = 0.03

READ_LIMIT = 4000

# ------------------------------------------------------------------ schemas
TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "local_video",
            "description": "Generate an original video on the PC, check a video job, or resume an existing job. No upload.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["start", "status", "latest", "resume", "doctor"]},
                    "story": {"type": "string", "description": "The user's story and creative direction for a new video."},
                    "job_id": {"type": "string"},
                    "seconds": {"type": "integer", "minimum": 6, "maximum": 60},
                    "style": {"type": "string", "enum": ["town", "cinematic"]},
                    "profile": {"type": "string", "enum": ["draft", "standard"]},
                    "reference": {"type": "string", "description": "Optional local image path supplied by the user."},
                    "reference_clip": {"type": "string", "description": "Optional user-provided local clip to study for pacing and direction."},
                    "captions": {"type": "boolean"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "continue_or_edit_work",
            "description": (
                "Read or change what the user is working on. Use read_selection/read_active_file to see code or text "
                "before editing; insert_text pastes at the cursor of the user's work window (replacing any selection); "
                "write_file/append_file edit a file on disk (backup kept)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "read_selection", "read_active_file", "read_file", "read_clipboard",
                            "insert_text", "write_clipboard", "write_file", "append_file",
                        ],
                    },
                    "target_app": {"type": "string", "description": "Window/app name to act on. Empty = the user's current work window."},
                    "content": {"type": "string", "description": "Text/code to insert or write."},
                    "path": {"type": "string", "description": "File path for read_file/write_file/append_file. Empty = the file open in the editor."},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_screen_region",
            "description": "Look at the screen in high resolution to read code, errors, UI, or diagrams, and answer a question about it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "focus_area": {
                        "type": "string",
                        "enum": ["active_window", "monitor", "all", "top_half", "bottom_half", "left_half", "right_half", "center"],
                    },
                    "question": {"type": "string"},
                },
                "required": ["question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_camera_view",
            "description": "Look through the webcam at the user's physical workspace (objects, circuits, notes, gestures) and answer a question.",
            "parameters": {
                "type": "object",
                "properties": {"question": {"type": "string"}},
                "required": ["question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pc_automation",
            "description": (
                "Control the PC. command_type: open_app (target=app name), open_url, focus_window/minimize_window/"
                "maximize_window (target=window name), list_windows, run_shell (target=PowerShell command; destructive "
                "commands are blocked), media (target=play_pause to pause or resume|next|previous), volume (target=up|down with "
                "args.percent, target=set with args.level 0-100, target=mute), hotkey (target like 'ctrl+s'), "
                "type_text (target=text typed into the work window). To play a video or song: open_url "
                "https://www.youtube.com/results?search_query=..., then computer_task to click it if they want it playing."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command_type": {
                        "type": "string",
                        "enum": [
                            "open_app", "open_url", "focus_window", "minimize_window", "maximize_window", "list_windows",
                            "run_shell", "media", "volume", "hotkey", "type_text",
                        ],
                    },
                    "target": {"type": "string"},
                    "args": {"type": "object", "description": "Optional extras, e.g. {\"percent\": 10}, {\"level\": 40} or {\"cwd\": \"C:/project\"}."},
                },
                "required": ["command_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "computer_task",
            "description": (
                "Hand a multi-step job to your agent team. It plans the work and runs several sub-agents at once, "
                "each in its own invisible background browser with its own cursor (plus one desktop agent for local "
                "apps), then reports one combined answer while the user keeps working. Use for research and "
                "comparisons, reading Gmail and prioritising it, checking Google Calendar, and multi-step "
                "website/app workflows. Read-and-prepare only: agents never send, post, buy or delete. Use "
                "pc_automation instead for a single quick command (open an app, volume, a hotkey)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "The complete task in one clear instruction, including every detail the user gave."},
                },
                "required": ["goal"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "smart_light",
            "description": (
                "Control the user's Govee light bulb. action: on | off | color (color = a name like 'red', "
                "'warm white', or a hex code; optional level) | brightness (level 1-100) | scene (scene = focus, "
                "reading, relax, night, movie, party, jarvis, or 'screen sync' to follow the screen colours) | status. "
                "The Google Home Mini speaker can't be controlled."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["on", "off", "color", "brightness", "scene", "status"]},
                    "color": {"type": "string"},
                    "level": {"type": "integer", "description": "Brightness 1-100."},
                    "scene": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "agent_jobs",
            "description": (
                "List or stop the background agent jobs started with computer_task (several can run at once). "
                "action list: what each job is doing. action stop: stop one job (job = its number or words from its "
                "goal, e.g. 'weather') or every job (job = 'all')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "stop"]},
                    "job": {"type": "string", "description": "Job number, words from its goal, or 'all'."},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "routines",
            "description": (
                "Scheduled, proactive work by the agent team. kind brief = report every run (e.g. a morning brief from "
                "Gmail + Calendar), watch = check and alert only when alert_if is met with something new (prices, page "
                "changes, upcoming meetings), task = any job on a schedule. Actions: list, create, update, delete, "
                "run_now, pause, resume. schedule examples: 'weekdays at 8:30', 'daily at 7pm', 'every 30 minutes from "
                "9am to 6pm', 'mon,thu at 18:00', 'in 20 minutes'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "create", "update", "delete", "run_now", "pause", "resume"]},
                    "name": {"type": "string", "description": "Routine name, e.g. 'Morning brief', 'ETH price watch'."},
                    "goal": {"type": "string", "description": "What the agents do each run, complete and self-contained."},
                    "schedule": {"type": "string"},
                    "kind": {"type": "string", "enum": ["brief", "watch", "task"]},
                    "alert_if": {"type": "string", "description": "Watch only: when to alert, e.g. 'the price is below $1300'."},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "teach",
            "description": (
                "Learn a browser workflow by watching the user do it once; it becomes a reusable skill for the agents "
                "and routines. start (optional name, start_url) opens a recording window; stop = the user is done "
                "showing; cancel; list skills; delete a skill by name."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["start", "stop", "cancel", "list", "delete"]},
                    "name": {"type": "string"},
                    "start_url": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_user_memory",
            "description": "Save an important, lasting fact about the user or their projects (e.g. a preference, a milestone, a correction).",
            "parameters": {
                "type": "object",
                "properties": {
                    "fact": {"type": "string", "description": "Third-person statement starting with 'User'."},
                    "category": {"type": "string", "enum": list(MEMORY.categories)},
                    "supersede_old": {"type": "boolean", "description": "True if this replaces an older, now-wrong fact."},
                },
                "required": ["fact", "category"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recall_memory",
            "description": "Search long-term memory for past conversations, fixes, or facts about the user.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
]


def mcp_tool_list() -> list[dict]:
    """Same tools in Model Context Protocol ``tools/list`` shape."""
    return [
        {"name": t["function"]["name"], "description": t["function"]["description"], "inputSchema": t["function"]["parameters"]}
        for t in TOOL_SCHEMAS
    ]


# ------------------------------------------------------------------ safety
_BLOCKED = [
    r"\b(remove-item|rm|rmdir|rd|del|erase|ri|clear-content|clear-recyclebin)\b",
    r"\b(format|format-volume|diskpart|clear-disk|initialize-disk|remove-partition|mkfs)\b",
    r"\b(shutdown|restart-computer|stop-computer|logoff)\b",
    r"\breg(\.exe)?\s+(delete|add|import)\b",
    r"\b(bcdedit|vssadmin|takeown|icacls|cipher)\b",
    r"\bset-executionpolicy\b",
    r"\b(iex|invoke-expression)\b",
    r"\b(new|set|remove)-itemproperty\b",
    r"\b(stop-service|set-service|sc(\.exe)?\s+(delete|stop|config))\b",
    r"\bstop-process\b.*\b(lsass|csrss|winlogon|wininit|services|smss|svchost|explorer)\b",
    r"\bnet\s+(user|localgroup)\b",
    r"\b(set-content|out-file|add-content|new-item|move-item|rename-item)\b",
    r"\bgit\s+(reset\s+--hard|clean\s+-\w*f|push\b.*--force|push\b.*\s-f\b)",
    r"\b(disable-netadapter|disable-computerrestore|set-mppreference)\b",
    r"\bwmic\b",
]
_BLOCKED_RE = re.compile("|".join(_BLOCKED), re.I)


def shell_block_reason(cmd: str) -> str | None:
    m = _BLOCKED_RE.search(cmd)
    if m:
        return f"blocked for safety (matched '{m.group(0)}')"
    stripped = re.sub(r"\d?>\s*&\d|>\s*\$null", "", cmd, flags=re.I)
    if ">" in stripped:
        return "blocked for safety (output redirection can overwrite files)"
    return None


def _is_writable(path: Path) -> bool:
    try:
        rp = path.resolve()
    except OSError:
        return False
    return any(rp.is_relative_to(root.resolve()) for root in ACTIONS.write_roots if root.exists())


SEND_INTENT = re.compile(
    r"\b(reply|respond|send|forward|email (him|her|them|back)|message (him|her|them)|text (him|her|them)|"
    r"post|tweet|publish|share (it|this|with)|invite|rsvp|draft (a |an )?(reply|response|email|message))\b",
    re.I,
)
BUY_INTENT = re.compile(
    r"\b(buy|purchase|checkout|check out|add (it |this |that |them )?to (my |the )?(cart|bag|basket)|place (an |the |my )?order|"
    r"order (it|this|that|them|one|me|some|a|an|the)|pay (for (it|this|that|them|the|my)|it|him|her|them)|subscribe to|"
    r"book (a|an|the|me|my)|reserve (a|an|the|me))\b",
    re.I,
)
_READ_ONLY_WORK = {"read_selection", "read_active_file", "read_file", "read_clipboard"}
_ACTION_WORDS = re.compile(
    r"\b(type|write|insert|paste|put|add|append|replace|change|edit|fix|refactor|rename|update|continue|finish|"
    r"complete|implement|save|copy|open|launch|start|run|execute|close|quit|press|hit|click|play|pause|resume|"
    r"skip|next|previous|stop|mute|unmute|volume|louder|quieter|turn (it )?(up|down)|switch|focus|go to|"
    r"minimi[sz]e|maximi[sz]e|search|google|look up|create|make|generate|render|install|build|commit|remember|forget|"
    r"note|send|do it|go ahead|yes|yeah|yep|sure|please|confirm|proceed|find|check|look for|navigate|show me|"
    r"download|upload|fill|set( up)?|enable|disable|turn (on|off)|sign (in|out)|log (in|out)|reply|schedule|"
    r"book|organi[sz]e|sort|move|take (over|control)|dim|brighten|lights?|lamp|bulb|(can|could|would|will) you|i (want|need) you to)\b",
    re.I,
)


def is_side_effect(name: str, args: dict) -> bool:
    if name == "local_video":
        return args.get("action") in {"start", "resume"}
    if name == "continue_or_edit_work":
        return args.get("action") not in _READ_ONLY_WORK
    if name == "pc_automation":
        return args.get("command_type") != "list_windows"
    if name == "smart_light":
        return args.get("action") != "status"
    if name == "agent_jobs":
        return args.get("action") == "stop"
    if name in ("routines", "teach"):
        return args.get("action") != "list"
    return name == "computer_task"


def explicit_action_request(user_text: str) -> bool:
    """Side-effect tools need a real instruction, not a stray half-heard phrase or a camera event."""
    text = re.sub(r"\[Attached:.*?\]", "", user_text or "").strip()
    if not text or text.startswith(("[Gesture]", "[Presence]")):
        return False
    if re.fullmatch(r"(yes|yeah|yep|sure|ok(ay)?|do it|go ahead|confirm|proceed)( please)?[.!]*", text, re.I):
        return True  # confirming something JARVIS just proposed
    return len(text.split()) >= 2 and bool(_ACTION_WORDS.search(text))


# ------------------------------------------------------------------ win32 helpers
def _clip_get() -> str:
    for _ in range(10):
        try:
            win32clipboard.OpenClipboard()
            try:
                if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                    return win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
                return ""
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            time.sleep(0.05)
    return ""


def _clip_set(text: str) -> None:
    for _ in range(10):
        try:
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
                return
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            time.sleep(0.05)
    raise RuntimeError("clipboard is busy")


def _visible_windows() -> list[tuple[int, str, str]]:
    out: list[tuple[int, str, str]] = []

    def cb(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            title = win32gui.GetWindowText(hwnd)
            if title and title not in {"Program Manager", "Settings"}:
                try:
                    _, pid = win32process.GetWindowThreadProcessId(hwnd)
                    proc = psutil.Process(pid).name()
                except Exception:
                    proc = ""
                if pid != os.getpid():
                    out.append((hwnd, title, proc))
        return True

    win32gui.EnumWindows(cb, None)
    return out


def _find_window(name: str) -> int | None:
    name = name.lower().strip()
    aliases = {"vs code": "code.exe", "vscode": "code.exe", "terminal": "windowsterminal.exe", "chrome": "chrome.exe",
               "edge": "msedge.exe", "cursor": "cursor.exe", "explorer": "explorer.exe"}
    proc_hint = aliases.get(name)
    for hwnd, title, proc in _visible_windows():
        if (proc_hint and proc.lower() == proc_hint) or name in title.lower() or name == proc.lower().removesuffix(".exe"):
            return hwnd
    return None


def _focus(hwnd: int) -> bool:
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        # Windows only lets the foreground process steal focus; a synthetic ALT tap unlocks it.
        win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
        win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
        win32gui.SetForegroundWindow(hwnd)
        time.sleep(0.15)
        return win32gui.GetForegroundWindow() == hwnd
    except Exception as e:
        log.debug("focus failed: %s", e)
        return False


_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".next", "dist", "build", "target", ".cache", "AppData"}


def _find_file(name: str, workspace_hint: str = "") -> Path | None:
    if not name or len(name) > 120 or not re.search(r"\.\w{1,6}$", name):
        return None
    matches: list[Path] = []
    for root in ACTIONS.project_roots:
        if not root.exists():
            continue
        base_depth = len(root.parts)
        for dirpath, dirnames, filenames in os.walk(root):
            if len(Path(dirpath).parts) - base_depth >= 6:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")]
            if name in filenames:
                matches.append(Path(dirpath) / name)
            if len(matches) > 25:
                break
    if not matches:
        return None
    hint = workspace_hint.lower()
    matches.sort(key=lambda p: ((hint and hint in str(p).lower()) or False, p.stat().st_mtime), reverse=True)
    return matches[0]


# ------------------------------------------------------------------ registry
class ActionEngine:
    def __init__(self, perception, memory, client) -> None:
        self.perception = perception
        self.memory = memory
        self.client = client
        self.schemas = TOOL_SCHEMAS
        self._handlers: dict[str, Callable[[dict], Awaitable[str]]] = {
            "local_video": self.local_video,
            "continue_or_edit_work": self.continue_or_edit_work,
            "inspect_screen_region": self.inspect_screen_region,
            "inspect_camera_view": self.inspect_camera_view,
            "pc_automation": self.pc_automation,
            "update_user_memory": self.update_user_memory,
            "recall_memory": self.recall_memory,
            "computer_task": self.computer_task,
            "smart_light": self.smart_light,
            "agent_jobs": self.agent_jobs,
            "routines": self.routines_tool,
            "teach": self.teach_tool,
        }
        self.agent = None  # ComputerAgent, attached by the runtime
        self.light = None  # LightSync, attached by the runtime
        self.routines = None  # routines.Scheduler, attached by the runtime
        self.teacher = None  # teach.Teacher, attached by the runtime

    async def call(self, name: str, args: dict[str, Any] | str | None, user_text: str = "") -> str:
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except json.JSONDecodeError:
                args = {}
        args = args or {}
        handler = self._handlers.get(name)
        if not handler:
            return f"Unknown tool '{name}'."
        if is_side_effect(name, args) and not explicit_action_request(user_text):
            log.warning("blocked %s(%s): request %r isn't an explicit instruction", name, args, user_text)
            return (
                "Not executed: the user didn't clearly ask for this action. Don't retry; briefly ask what they want "
                "you to do."
            )
        state.set_status(Status.ACTING, name.replace("_", " "))
        bus.emit("tool", {"name": name, "args": {k: (str(v)[:80]) for k, v in args.items()}})
        t0 = time.perf_counter()
        try:
            result = await handler(args)
        except Exception as e:
            log.exception("tool %s failed", name)
            result = f"Tool error: {e}"
        log.info("tool %s(%s) -> %.0f ms: %s", name, json.dumps(args)[:200], (time.perf_counter() - t0) * 1000, result[:160])
        return result

    async def local_video(self, args: dict) -> str:
        import local_video

        action = args["action"]
        if action == "doctor":
            result = await asyncio.to_thread(local_video.doctor)
        elif action == "latest":
            result = local_video.latest()
        elif action == "start":
            result = await asyncio.to_thread(
                local_video.start, args.get("story", ""), args.get("seconds", 18),
                args.get("style", "town"), args.get("profile", "standard"),
                args.get("reference"), args.get("captions"),
                None, args.get("reference_clip"),
            )
        elif action in {"status", "resume"}:
            job = local_video.job_path(args.get("job_id"))
            if action == "resume":
                local_video.launch(job)
            result = local_video.read(job / "status.json")
        else:
            raise ValueError("Unknown local video action.")
        return json.dumps(result, ensure_ascii=False)

    # ---------------------------------------------------------- work tools
    def _target_hwnd(self, target_app: str | None) -> int | None:
        if target_app:
            return _find_window(target_app)
        return self.perception.work_window.hwnd or None

    def _active_file(self) -> Path | None:
        win = self.perception.work_window
        parts = [p.strip() for p in re.split(r"\s[-\u2014]\s", re.sub(r"^[●•*]\s*", "", win.title))]
        name = parts[0] if parts else ""
        if os.path.isabs(name) and os.path.exists(name):
            return Path(name)
        hint = parts[1] if len(parts) > 2 else ""
        return _find_file(name, hint)

    async def continue_or_edit_work(self, a: dict) -> str:
        action = a.get("action", "")
        content = a.get("content", "") or ""
        target = a.get("target_app") or ""

        if action == "read_clipboard":
            text = _clip_get()
            return f"Clipboard ({len(text)} chars):\n{text[:READ_LIMIT]}" if text else "Clipboard is empty."
        if action == "write_clipboard":
            _clip_set(content)
            return f"Copied {len(content)} chars to the clipboard."

        if action in {"read_selection", "insert_text"}:
            hwnd = self._target_hwnd(target)
            if not hwnd:
                return "I couldn't find the window to work in."

            def _do() -> str:
                saved = _clip_get()
                if not _focus(hwnd):
                    return "Couldn't bring that window to the front (Windows blocked focus); click into it and ask again."
                if action == "read_selection":
                    _clip_set("")
                    pyautogui.hotkey("ctrl", "c")
                    time.sleep(0.25)
                    text = _clip_get()
                    _clip_set(saved)
                    if not text:
                        return "Nothing is selected. Select the code or text first, or ask me to read the active file."
                    return f"Selected text ({len(text)} chars):\n{text[:READ_LIMIT]}"
                _clip_set(content)
                pyautogui.hotkey("ctrl", "v")
                time.sleep(0.3)
                _clip_set(saved)
                return f"Inserted {len(content)} chars into {win32gui.GetWindowText(hwnd)[:60]}."

            return await asyncio.to_thread(_do)

        if action == "read_active_file":
            path = await asyncio.to_thread(self._active_file)
            if not path:
                return f"Couldn't locate the file for window '{self.perception.work_window.title}'. Give me the path."
            a = {**a, "path": str(path)}
            action = "read_file"

        if action in {"read_file", "write_file", "append_file"}:
            raw = a.get("path") or ""
            path = Path(os.path.expandvars(os.path.expanduser(raw))) if raw else await asyncio.to_thread(self._active_file)
            if not path:
                return "Which file? I couldn't work it out from the active window."
            if action == "read_file":
                if not path.is_file():
                    return f"{path} doesn't exist."
                text = path.read_text(encoding="utf-8", errors="replace")
                tail = "" if len(text) <= READ_LIMIT else f"\n... [truncated, {len(text)} chars total]"
                return f"{path} ({len(text.splitlines())} lines):\n{text[:READ_LIMIT]}{tail}"
            if not _is_writable(path):
                return f"Writing to {path} isn't allowed (outside the permitted folders)."
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                backup = path.with_name(path.name + ".jarvis.bak")
                backup.write_bytes(path.read_bytes())
            with open(path, "a" if action == "append_file" else "w", encoding="utf-8", newline="") as f:
                f.write(content)
            verb = "Appended to" if action == "append_file" else "Wrote"
            return f"{verb} {path} ({len(content)} chars). Backup saved as .jarvis.bak."
        return f"Unknown action '{action}'."

    async def inspect_screen_region(self, a: dict) -> str:
        area = a.get("focus_area") or "active_window"
        question = a.get("question") or "Describe what is on screen."
        img = await asyncio.to_thread(self.perception.screen_b64, area, 1600)
        if not img:
            return "Screen access is turned off."
        win = self.perception.work_window
        prompt = f"Active window: {win.app} - {win.title}\nQuestion: {question}\nQuote exact text (errors, file names, line numbers) when relevant."
        return await self.client.describe_image(img, prompt, max_tokens=260)

    async def inspect_camera_view(self, a: dict) -> str:
        img = await asyncio.to_thread(self.perception.camera_b64, None)
        if not img:
            return "The camera is off or unavailable."
        return await self.client.describe_image(img, a.get("question") or "Describe what you see.", max_tokens=200)

    # ---------------------------------------------------------- pc control
    async def pc_automation(self, a: dict) -> str:
        kind = a.get("command_type", "")
        target = (a.get("target") or "").strip()
        extra = a.get("args") or {}
        if isinstance(extra, str):
            try:
                extra = json.loads(extra)
            except json.JSONDecodeError:
                extra = {}

        if kind == "run_shell":
            return await self._run_shell(target, extra.get("cwd"))
        if kind == "list_windows":
            wins = await asyncio.to_thread(_visible_windows)
            return "Open windows:\n" + "\n".join(f"- {t[:70]} ({p})" for _, t, p in wins[:25])
        return await asyncio.to_thread(self._pc_sync, kind, target, extra)

    def _pc_sync(self, kind: str, target: str, extra: dict) -> str:
        if kind == "open_app":
            apps = {
                "vs code": "code", "vscode": "code", "visual studio code": "code", "terminal": "wt",
                "windows terminal": "wt", "file explorer": "explorer", "explorer": "explorer", "calculator": "calc",
                "task manager": "taskmgr", "settings": "ms-settings:", "spotify": "spotify:", "notepad": "notepad",
                "chrome": "chrome", "edge": "msedge", "powershell": "powershell", "cursor": "cursor",
            }
            exe = apps.get(target.lower(), target)
            if not exe or re.search(r"[&|<>^;\"]", exe):
                return "That app name looks unsafe; not launching."
            if exe.endswith(":"):
                os.startfile(exe)
            else:
                subprocess.Popen(["cmd", "/c", "start", "", exe], creationflags=subprocess.CREATE_NO_WINDOW)
            return f"Opening {target}."
        if kind == "open_url":
            if not re.match(r"^https?://", target):
                target = "https://" + target
            os.startfile(target)
            return f"Opened {target}."
        if kind in {"focus_window", "minimize_window", "maximize_window"}:
            hwnd = _find_window(target) if target else self.perception.work_window.hwnd
            if not hwnd:
                return f"No window matching '{target}'."
            if kind == "focus_window":
                ok = _focus(hwnd)
                return f"Switched to {win32gui.GetWindowText(hwnd)[:60]}." if ok else "Windows blocked the focus change."
            win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE if kind == "minimize_window" else win32con.SW_MAXIMIZE)
            return "Done."
        if kind == "media":
            key = {"play_pause": "playpause", "play": "playpause", "pause": "playpause", "next": "nexttrack",
                   "previous": "prevtrack", "stop": "stop"}.get(target.lower())
            if not key:
                return "Media target must be play_pause, next, previous or stop."
            pyautogui.press(key)
            return f"Media: {target}."
        if kind == "volume":
            # Each media key press is 2 percentage points.
            t = (target or str(extra.get("target", ""))).lower()
            pct_raw = extra.get("percent", extra.get("steps"))
            if t not in {"up", "down", "mute", "set"}:
                if "level" in extra:
                    t = "set"
                elif pct_raw is not None:
                    t = "down" if float(pct_raw) < 0 else "up"
            if t == "set":
                level = max(0, min(100, int(extra.get("level", 50))))
                pyautogui.press("volumedown", presses=50, interval=0.005)
                pyautogui.press("volumeup", presses=round(level / 2), interval=0.005)
                return f"Volume set to {level}%."
            key = {"up": "volumeup", "down": "volumedown", "mute": "volumemute"}.get(t)
            if not key:
                return "Volume target must be up, down, mute or set."
            if key == "volumemute":
                pyautogui.press(key)
                return "Toggled mute."
            pct = abs(int(float(extra.get("percent") or 2 * float(extra.get("steps", 5)))))
            presses = max(1, min(50, round(pct / 2)))
            pyautogui.press(key, presses=presses, interval=0.005)
            return f"Volume {t} by {presses * 2}%."
        if kind == "hotkey":
            keys = [k.strip().lower() for k in re.split(r"[+\s]+", target) if k.strip()]
            if not keys or any(k not in pyautogui.KEYBOARD_KEYS for k in keys):
                return f"Unrecognised hotkey '{target}'."
            if ("win" in keys and "l" in keys) or ("alt" in keys and "f4" in keys and not extra.get("confirmed")):
                return "That hotkey could close or lock things; ask the user to confirm first."
            hwnd = _find_window(extra["window"]) if extra.get("window") else self.perception.work_window.hwnd
            if hwnd:
                _focus(hwnd)
            pyautogui.hotkey(*keys)
            return f"Pressed {'+'.join(keys)}."
        if kind == "type_text":
            hwnd = self.perception.work_window.hwnd
            if hwnd and not _focus(hwnd):
                return "Couldn't focus the work window."
            pyautogui.write(target, interval=0.005)
            return f"Typed {len(target)} chars."
        return f"Unknown command_type '{kind}'."

    async def _run_shell(self, cmd: str, cwd: str | None) -> str:
        if not cmd:
            return "No command given."
        reason = shell_block_reason(cmd)
        if reason:
            return f"Command {reason}. Tell the user to run it themselves if they really want it."
        workdir = Path(cwd).expanduser() if cwd else Path.home()
        if not workdir.is_dir():
            workdir = Path.home()

        def _run() -> str:
            try:
                p = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", cmd],
                    cwd=workdir, capture_output=True, text=True, timeout=ACTIONS.shell_timeout_s,
                    creationflags=subprocess.CREATE_NO_WINDOW, encoding="utf-8", errors="replace",
                )
            except subprocess.TimeoutExpired:
                return f"Timed out after {ACTIONS.shell_timeout_s:.0f}s."
            out = (p.stdout or "") + (("\n[stderr]\n" + p.stderr) if p.stderr.strip() else "")
            out = out.strip() or "(no output)"
            if len(out) > 2500:
                out = "...\n" + out[-2500:]
            return f"exit code {p.returncode}\n{out}"

        return await asyncio.to_thread(_run)

    async def computer_task(self, a: dict) -> str:
        goal = (a.get("goal") or "").strip()
        if not goal:
            return "No goal given."
        if not self.agent:
            return "Computer control isn't available."
        if SEND_INTENT.search(goal):
            return (
                "Refused: you never send, reply, forward, post or share anything for the user. Instead write the draft "
                "right in your answer (short) so they can send it themselves. If you need to read the original "
                "message first, start a computer_task that only reads it."
            )
        if BUY_INTENT.search(goal):  # research it instead; the buy itself is always the user's
            goal += (" — RESEARCH ONLY: never buy, order, pay, book or add anything to a cart. Find the best option(s) "
                     "with price, seller and the direct link so the user can buy it themselves.")
            return "Note for the user: you won't buy it, you'll find the best option and the link. " + self.agent.start(goal)
        return self.agent.start(goal)

    # ---------------------------------------------------------- memory
    async def agent_jobs(self, a: dict) -> str:
        if not self.agent:
            return "The agent team isn't available."
        if a.get("action") != "stop":
            return self.agent.describe()
        if not self.agent.running:
            return "No agent jobs are running."
        ids = self.agent.find(str(a.get("job") or "all"))
        if not ids:
            return f"No job matches {a.get('job')!r}. Running: {self.agent.describe()}"
        goals = [self.agent.jobs[i].goal for i in ids]
        for i in ids:
            self.agent.cancel(i)
        return f"Stopped {len(ids)} job{'s' if len(ids) > 1 else ''}: " + "; ".join(goals)

    async def routines_tool(self, a: dict) -> str:
        r = self.routines
        if not r:
            return "Routines aren't available."
        act, name = a.get("action"), str(a.get("name") or "")
        if act == "create":
            goal = str(a.get("goal") or "")
            if SEND_INTENT.search(goal) or BUY_INTENT.search(goal):
                return "Refused: routines only read and prepare; they never send, reply, post, share or buy anything."
            return r.create(name, goal, str(a.get("schedule") or ""), str(a.get("kind") or "brief"), str(a.get("alert_if") or ""))
        if act == "update":
            if SEND_INTENT.search(str(a.get("goal") or "")) or BUY_INTENT.search(str(a.get("goal") or "")):
                return "Refused: routines only read and prepare; they never send, reply, post, share or buy anything."
            return r.update(name, str(a.get("goal") or ""), str(a.get("schedule") or ""), str(a.get("kind") or ""),
                            str(a.get("alert_if") or ""))
        if act == "delete":
            return r.delete(name)
        if act == "run_now":
            return r.run_now(name)
        if act in ("pause", "resume"):
            return r.set_enabled(name, act == "resume")
        return r.list_text()

    async def teach_tool(self, a: dict) -> str:
        t = self.teacher
        if not t:
            return "Teach mode isn't available."
        import skills

        act = a.get("action")
        if act == "start":
            return await t.start(str(a.get("name") or ""), str(a.get("start_url") or ""))
        if act in ("stop", "cancel"):
            return await t.finish(cancel=act == "cancel")
        if act == "delete":
            return "Deleted that skill." if skills.delete(str(a.get("name") or "")) else "I don't have a skill by that name."
        listed = skills.plan_lines()
        return f"Skills you taught me:\n{listed}" if listed else "You haven't taught me any skills yet."

    async def smart_light(self, a: dict) -> str:
        if not self.light:
            return "Light control isn't available."
        level = a.get("level")
        try:
            level = int(level) if level not in (None, "") else None
        except (TypeError, ValueError):
            level = None
        return await asyncio.to_thread(
            self.light.command, str(a.get("action", "")), str(a.get("color") or ""), level, str(a.get("scene") or "")
        )

    async def update_user_memory(self, a: dict) -> str:
        fact = (a.get("fact") or "").strip()
        if not fact:
            return "No fact given."
        res = await self.memory.add_fact(
            fact, a.get("category", "other"), 0.95, source="explicit", supersede_old=bool(a.get("supersede_old"))
        )
        if res["action"] == "reinforced":
            return "Already knew that; reinforced it."
        if res.get("replaced"):
            return f"Remembered. Replaced old note: {res['replaced']}"
        return "Remembered."

    async def recall_memory(self, a: dict) -> str:
        hits = await self.memory.retrieve(a.get("query", ""), k=5, min_sim=0.4)
        return "\n".join(h.fmt() for h in hits) if hits else "Nothing relevant in memory."


if __name__ == "__main__":
    import sys

    if "--schemas" in sys.argv:
        print(json.dumps(mcp_tool_list(), indent=2))
