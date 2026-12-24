"""PC action tools with OpenAI/Ollama function schemas and an MCP-style export.

Design rules:
* Every tool returns a short plain-text result the model can speak from.
* Anything that edits files makes a ``.jarvis.bak`` backup and only writes under
  ``ACTIONS.write_roots``. Shell commands pass a destructive-command blocklist.
* Typing/pasting goes to the user's *work window* (last focused non-Buddy window),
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

import net_policy
from config import ACTIONS, MEMORY
from core import Status, bus, state

log = logging.getLogger("jarvis.actions")
pyautogui.FAILSAFE = True  # slam the mouse into a screen corner to abort GUI automation
pyautogui.PAUSE = 0.03

READ_LIMIT = 12000  # room for read-aloud / detailed explain of a file or selection

# ------------------------------------------------------------------ schemas
TOOL_SCHEMAS: list[dict] = [
    {"type": "function", "function": {
        "name": "process_monitor",
        "description": "Find Windows processes, watch a PID until it exits, list watches, or stop watching.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["find", "watch", "status", "unwatch"]},
            "name": {"type": "string", "description": "Optional executable name filter for find."},
            "pid": {"type": "integer", "description": "Exact process ID for watch or unwatch."},
        }, "required": ["action"]},
    }},
    {"type": "function", "function": {
        "name": "fetch_youtube",
        "description": (
            "Save a YouTube video on this PC with yt-dlp and FFmpeg. Pass the watch URL. "
            "If you only have a title, pass that and the tool resolves one watch URL locally. "
            "format mp4 is best MP4 video up to 1080p plus best M4A audio. format mp3 is audio only. "
            "Do not open a browser download, YouTube Studio, or any converter site. Returns the local path."
        ),
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "YouTube watch, shorts, or youtu.be URL."},
            "title": {"type": "string", "description": "Video title, used only when url is empty."},
            "format": {"type": "string", "enum": ["mp4", "mp3"], "description": "mp4 for picture, mp3 for audio only. Defaults to mp4."},
        }, "required": []},
    }},
    {"type": "function", "function": {
        "name": "convert_media",
        "description": "Convert a file that is already on this PC into a new MP4, or extract MP3 audio. For a YouTube URL, use fetch_youtube.",
        "parameters": {"type": "object", "properties": {
            "source": {"type": "string", "description": "Absolute path of an existing local audio or video file."},
            "format": {"type": "string", "enum": ["mp4", "mp3"]},
        }, "required": ["source", "format"]},
    }},
    {"type": "function", "function": {
        "name": "local_song",
        "description": "Generate an original standalone WAV using local HeartMuLa after the user requests it and song details are clear.",
        "parameters": {"type": "object", "properties": {
            "lyrics": {"type": "string", "description": "Original or user-supplied lyrics, or [Instrumental]."},
            "tags": {"type": "string", "description": "Genre, mood, tempo, instruments, language and vocal direction."},
            "seconds": {"type": "integer", "minimum": 10, "maximum": 60},
        }, "required": ["lyrics", "tags"]},
    }},
    {
        "type": "function",
        "function": {
            "name": "openjutsu",
            "description": (
                "Replace a person in a local video with a character photo using Openjutsu (MiniMax H3). "
                "Use start for a monitored batch. Actions: doctor, ensure, start, status."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["doctor", "ensure", "start", "status"]},
                    "video": {"type": "string", "description": "Local MP4 (or MOV/MKV/WebM) to edit."},
                    "character": {"type": "string", "description": "Local character photo path."},
                    "role": {"type": "string", "description": "Who they replace, e.g. the singer. Leave empty to auto-name."},
                    "mode": {"type": "string", "enum": ["simple", "montage"], "description": "Use montage when selecting one performer among several. Give role as who - visible clothing and features."},
                    "vertical": {"type": "boolean", "description": "For Shorts or vertical requests, center-crop the final export to 720x1280."},
                    "face_reference": {"type": "string", "description": "Local face reference for a separate MiniMax face repair after each swap segment."},
                    "bit_seconds": {"type": "number", "description": "Segment length. Use about 5–6 seconds for the MiniMax face repair workflow."},
                    "target": {"type": "string", "description": "SAM track text. Default person."},
                    "seconds": {"type": "number", "description": "How many seconds from the start to use. Default 30, maximum 60."},
                    "start_at": {"type": "number", "description": "Seconds into the source to begin."},
                    "job_id": {"type": "string"},
                    "no_lip_sync": {"type": "boolean", "description": "True for music videos the character should not lip-sync. Default true."},
                    "resolution": {"type": "string", "enum": ["480p", "576p", "736p", "768p", "1080p"], "description": "Output resolution. Default 736p."},
                    "motion": {"type": "integer", "enum": [512, 768, 1376], "description": "Motion reference size. Default 768."},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_video",
            "description": "Propose an original local video for approval, check a video job, or resume an existing job.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["propose", "propose_animate", "animate_doctor", "status", "latest", "resume", "doctor"]},
                    "story": {"type": "string", "description": "The user's story and creative direction for a new video."},
                    "job_id": {"type": "string"},
                    "seconds": {"type": "integer", "minimum": 6, "maximum": 60},
                    "style": {"type": "string", "enum": ["town", "cinematic"]},
                    "profile": {"type": "string", "enum": ["draft", "standard"]},
                    "reference": {"type": "string", "description": "Optional local image path supplied by the user."},
                    "reference_clip": {"type": "string", "description": "Optional user-provided local clip to study for pacing and direction."},
                    "motion_clip": {"type": "string", "description": "Local dance clip for Wan Animate."},
                    "animate_mode": {"type": "string", "enum": ["move", "mix"]},
                    "animate_seconds": {"type": "number", "minimum": 1, "maximum": 4},
                    "clip_offset": {"type": "number", "minimum": 0},
                    "target_mask": {"type": "string", "description": "White silhouette on black drawn on the first frame of the selected clip segment."},
                    "target_person": {"type": "string", "description": "For Mix, identify the existing performer by visible clothing or appearance if no mask is supplied."},
                    "character_query": {"type": "string", "description": "Google Images query for a full-body character image."},
                    "web_references": {"type": "boolean", "description": "Search Google Images for shots without supplied images. Defaults to true. Set false for an offline render."},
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
                "Spawn YOUR own background agents (the built-in team, not Cursor). Call this whenever the user says "
                "to spawn agents, run subagents, or do a multi-step job. It plans the work and runs several "
                "sub-agents at once, each in its own visible tiled browser with its own independent cursor (plus one desktop agent "
                "for local apps). Browser agents work alongside the user; desktop actions may need the user to pause. The team shares findings and reports one combined answer. Use for research, "
                "comparisons, reading Gmail and prioritising it, checking Google Calendar, and multi-step "
                "website/app workflows. Set mode=desktop when asked to take control of the screen, use the current window, "
                "or visibly operate the user's desktop. Preserve that request in the goal. Read-and-prepare only: agents never send, post, buy or delete. Use "
                "pc_automation instead for a single quick command (open an app, volume, a hotkey)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "The complete task in one clear instruction, including every detail the user gave."},
                    "mode": {"type": "string", "enum": ["auto", "desktop"], "description": "desktop = take control of the current screen with the visible agent cursor; auto = plan independent browser workers as appropriate."},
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
                "Control the user's Govee light bulbs. action: on | off | color (color = a name like 'red', "
                "'warm white', or a hex code; optional level) | brightness (level 1-100) | scene (scene = focus, "
                "reading, relax, night, movie, party, buddy, or 'screen sync' for four bulbs to follow the four "
                "quadrants of the center third of the screen while BuddyAI is idle) | status | scan | open_controls "
                "(open the standalone Govee Screen Sync desktop app when asked to open Govee or its controls). "
                "For requests to sync the bulbs to the screen, use action scene with scene 'screen sync'. "
                "The Google Home Mini speaker can't be controlled."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["on", "off", "color", "brightness", "scene", "status", "scan", "open_controls"]},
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


# How our tools say that they did not do it.
TOOL_FAILED = re.compile(r"(?:(?:tool )?error\b|not executed|failed\b|couldn't|could not|can't|cannot|which file\?|file not found|not found|verification failed|unknown (?:tool|action)"
                         r"|blocked|refused|denied|not allowed)|[^\n]{0,300}\b(?:isn't allowed|nothing was saved|doesn't exist)\b", re.I)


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
    r"complete|implement|save|copy|convert|extract|monitor|watch|open|launch|start|run|execute|close|quit|press|hit|click|play|pause|resume|"
    r"skip|next|previous|stop|mute|unmute|volume|louder|quieter|turn (it )?(up|down)|switch|focus|go to|"
    r"minimi[sz]e|maximi[sz]e|search|google|look up|create|make|generate|render|install|build|commit|remember|forget|"
    r"note|send|do it|go ahead|yes|yeah|yep|sure|please|confirm|proceed|find|check|look for|navigate|show me|"
    r"download|upload|fill|set( up)?|enable|disable|turn (on|off)|sign (in|out)|log (in|out)|reply|schedule|"
    r"book|organi[sz]e|sort|move|take (over|control)|dim|brighten|lights?|lamp|bulb|(can|could|would|will) you|i (want|need) you to|"
    r"subagent|agents?)\b",
    re.I,
)


def is_side_effect(name: str, args: dict) -> bool:
    if name == "process_monitor":
        return args.get("action") in {"watch", "unwatch"}
    if name in {"local_song", "convert_media", "fetch_youtube"}:
        return True
    if name == "openjutsu" and args.get("action") in {"ensure", "start"}:
        return True
    if name == "local_video":
        return args.get("action") == "resume"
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
        return True  # confirming something Buddy just proposed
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
            "openjutsu": self.openjutsu,
            "process_monitor": self.process_monitor,
            "local_song": self.local_song,
            "fetch_youtube": self.fetch_youtube,
            "convert_media": self.convert_media,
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
        self.pending_video: dict | None = None
        self.process_watches: dict[int, tuple[str, asyncio.Task]] = {}
        self.agent = None  # ComputerAgent, attached by the runtime
        self.light = None  # LightSync, attached by the runtime
        self.routines = None  # routines.Scheduler, attached by the runtime
        self.teacher = None  # teach.Teacher, attached by the runtime

    async def call(self, name: str, args: dict[str, Any] | str | None, user_text: str = "") -> str:
        from safety_gate import Provenance, classify_risk, gate, verify_tool_result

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
        if (args.get("action") in {"read_file", "write_file", "append_file"} and not args.get("path")
                and re.search(r"[^\\/\s]\.\w{1,8}$", str(args.get("target_app") or ""))):
            args = {**args, "path": args["target_app"]}         # models sometimes put the file name there
        if args.get("content"):
            import pc_tools

            args = {**args, "content": pc_tools.fix_copied_words(str(args["content"]), pc_tools.text_to_copy(args, user_text))}
        tier = classify_risk(name, args)
        cached = gate.check_duplicate(name, args)
        if cached is not None:
            return cached
        allowed, reason, approved_by = await gate.authorize_async(
            name, args, user_text=user_text, provenance=Provenance.TRUSTED_USER, source="jarvis"
        )
        if not allowed:
            gate.store.log_run(
                turn_id="", tool=name, args=args, risk_tier=tier,
                decision="blocked", approved_by=approved_by, status="blocked",
                verified=False, duration_ms=0.0, result_preview=reason,
            )
            return reason
        state.set_status(Status.ACTING, name.replace("_", " "))
        bus.emit("tool", {"name": name, "args": {k: (str(v)[:80]) for k, v in args.items()}})
        t0 = time.perf_counter()
        try:
            result = await handler(args)
        except Exception as e:
            log.exception("tool %s failed", name)
            result = f"Tool error: {e}"
        dur_ms = (time.perf_counter() - t0) * 1000
        verified, _vmsg = verify_tool_result(name, args, result)
        if verified and not TOOL_FAILED.match(str(result)):     # a failure must be tried again, not repeated from memory
            gate.record_receipt(name, args, result)
        gate.store.log_run(
            turn_id="", tool=name, args=args, risk_tier=tier,
            decision="allowed", approved_by=approved_by,
            status="ok" if verified else "unverified", verified=verified,
            duration_ms=dur_ms, result_preview=result,
        )
        log.info("tool %s(%s) -> %.0f ms: %s", name, json.dumps(args)[:200], dur_ms, result[:160])
        return result

    async def process_monitor(self, args: dict) -> str:
        action = args["action"]
        if action == "find":
            name = args.get("name", "").casefold().strip()
            matches = [p.info for p in psutil.process_iter(["pid", "name"])
                       if p.info["name"] and name in p.info["name"].casefold()]
            return json.dumps({"matches": matches[:30], "total": len(matches)})
        if action == "status":
            return json.dumps([{"pid": pid, "name": name}
                               for pid, (name, _) in self.process_watches.items()])
        pid = args.get("pid")
        if type(pid) is not int or pid <= 0:
            raise ValueError("Provide a positive Windows process ID.")
        if action == "unwatch":
            watch = self.process_watches.pop(pid, None)
            if watch:
                watch[1].cancel()
            return "Watch removed." if watch else "That PID has no active watch."
        if action != "watch":
            raise ValueError("Unknown process monitor action.")
        if pid in self.process_watches:
            return f"Already watching PID {pid}."
        process = psutil.Process(pid)
        name = process.name()
        self.process_watches[pid] = (name, asyncio.create_task(self._watch_process(process, name)))
        return f"Watching {name} (PID {pid}). I’ll notify you when it exits."

    async def _watch_process(self, process, name):
        try:
            while process.is_running():
                await asyncio.sleep(3)
            text = f"{name} (PID {process.pid}) exited."
            bus.emit("alert", {"title": "Process monitor", "text": text})
            bus.emit("reply_done", text)
        finally:
            watch = self.process_watches.get(process.pid)
            if watch and watch[1] is asyncio.current_task():
                self.process_watches.pop(process.pid, None)

    async def fetch_youtube(self, args: dict) -> str:
        from local_video import fetch_youtube, resolve_youtube

        output_format = (args.get("format") or "mp4").lower()
        url = (args.get("url") or "").strip()
        title = (args.get("title") or "").strip()
        if not url and re.match(r"https?://", title, re.I):
            url = title
        if not url:
            url = await asyncio.to_thread(resolve_youtube, title)
        result = await asyncio.to_thread(fetch_youtube, url, output_format)
        return json.dumps(result, ensure_ascii=False)

    async def convert_media(self, args: dict) -> str:
        from local_video import convert_media

        result = await asyncio.to_thread(convert_media, args["source"], args["format"])
        return json.dumps(result, ensure_ascii=False)

    async def local_song(self, args: dict) -> str:
        from local_video import start_song

        result = await asyncio.to_thread(start_song, args["lyrics"], args["tags"], args.get("seconds", 60))
        return json.dumps(result, ensure_ascii=False)

    async def openjutsu(self, args: dict) -> str:
        import openjutsu

        action = args.get("action", "status")
        if action == "doctor":
            result = await asyncio.to_thread(openjutsu.doctor)
        elif action == "ensure":
            result = await asyncio.to_thread(openjutsu.ensure)
        elif action == "start":
            if not args.get("video") or not args.get("character"):
                raise ValueError("Openjutsu start needs a local video path and a character photo path.")
            result = await asyncio.to_thread(
                openjutsu.start_bits, args["video"], args["character"],
                role=args.get("role") or "", total_seconds=float(args.get("seconds") or 30),
                start_at=float(args.get("start_at") or 0), target=args.get("target") or "person",
                resolution=args.get("resolution") or "736p", motion=int(args.get("motion") or 768),
                no_lip_sync=bool(args.get("no_lip_sync", True)),
                mode=args.get("mode") or "simple",
                vertical=bool(args.get("vertical", False)),
                face_reference=args.get("face_reference"),
                bit_seconds=args.get("bit_seconds"),
            )
            return f"Openjutsu batch {result['job_id']} state {result['state']}. Use status with that ID."
        elif action == "status":
            result = await asyncio.to_thread(openjutsu.status, args.get("job_id"))
            if isinstance(result, dict) and result.get("output") and result.get("state") == "complete":
                return (
                    f"Openjutsu job complete. Finished video: {result['output']}\n"
                    + json.dumps(result, ensure_ascii=False)
                )
            if isinstance(result, dict) and result.get("kind") == "bits":
                return (
                    f"Bits progress {result.get('bits_done', 0)}/{result.get('bits_total', '?')} "
                    f"(state {result.get('state')}, current {result.get('current_bit')}).\n"
                    + json.dumps(result, ensure_ascii=False)
                )
        else:
            raise ValueError("Unknown openjutsu action.")
        return json.dumps(result, ensure_ascii=False)

    async def local_video(self, args: dict) -> str:
        import local_video

        action = args["action"]
        if action == "doctor":
            result = await asyncio.to_thread(local_video.doctor)
        elif action == "animate_doctor":
            from wan_animate import readiness
            result = await asyncio.to_thread(readiness, args.get("animate_mode", "move"))
        elif action == "propose_animate":
            return self.propose_animate(args)
        elif action == "latest":
            result = local_video.latest()
        elif action in {"start", "propose"}:
            return self.propose_video(args)
        elif action in {"status", "resume"}:
            job = local_video.job_path(args.get("job_id"))
            if action == "resume":
                local_video.launch(job)
            result = local_video.read(job / "status.json")
        else:
            raise ValueError("Unknown local video action.")
        return json.dumps(result, ensure_ascii=False)

    def propose_video(self, args: dict) -> str:
        story = args.get("story", "").strip()
        seconds = args.get("seconds", 60)
        style = args.get("style", "cinematic")
        profile = args.get("profile", "standard")
        if not story or len(story) > 12000 or type(seconds) is not int or not 6 <= seconds <= 60:
            raise ValueError("A video proposal needs a brief and a duration of 6 to 60 seconds.")
        seconds = max(seconds, 60)
        if style not in {"cinematic", "town"} or profile not in {"draft", "standard"}:
            raise ValueError("Invalid video style or quality setting.")
        self.pending_video = {
            "story": story, "seconds": seconds, "style": style, "profile": profile,
            "reference": args.get("reference"), "reference_clip": args.get("reference_clip"),
            "captions": args.get("captions"), "web_references": args.get("web_references", True),
        }
        return f"My {seconds}-second {style} video idea is this. {story} Does that sound right? Say approve video or tell me what to change."

    def propose_animate(self, args: dict) -> str:
        mode = args.get("animate_mode") or "move"
        if not args.get("character_query") and re.search(r"\bdexter morgan\b", args["story"], re.I):
            args = {**args, "character_query": "Dexter Morgan full body standing Michael C Hall"}
        motion = args.get("motion_clip")
        offset = args.get("clip_offset") or 0
        seconds = args.get("animate_seconds") or 0
        if motion:
            from wan_animate import footage_span
            span = footage_span(motion, full=not args.get("single_excerpt"), offset=offset, requested=seconds or None)
            offset, seconds = span["offset"], span["seconds"]
        self.pending_video = {
            "kind": "animate", "story": args["story"], "motion_path": motion,
            "character": args.get("reference"), "mask": args.get("target_mask"), "mode": mode,
            "offset": offset, "seconds": seconds or 3,
            "character_query": args.get("character_query"), "target_person": args.get("target_person"),
        }
        if not motion:
            return f"{args['story']} Send a YouTube URL or the path of the full local source video."
        if mode == "mix" and not (args.get("target_mask") or args.get("target_person")):
            return "Describe which dancer to replace by their visible clothing, or send a first-frame mask."
        if seconds >= 119:
            length = "the first minute"
        elif seconds >= 60:
            length = f"{seconds / 60:.1f} minutes"
        else:
            length = f"{seconds:.0f} seconds"
        return f"I'll replace the performer through {length}. {args['story']} Say approve video or tell me what to change."

    async def render_approved_video(self) -> str:
        import local_video

        proposal, self.pending_video = self.pending_video, None
        if not proposal:
            return "There is no video proposal to approve yet."
        if proposal.get("kind") == "animate" and (not proposal.get("motion_path")
                or (proposal.get("mode") == "mix" and not (proposal.get("mask") or proposal.get("target_person")))):
            self.pending_video = proposal
            return "The Animate proposal needs the local motion clip and, for Mix, a description or mask identifying the performer."
        try:
            if proposal.get("kind") == "animate":
                from wan_animate import start
                result = await asyncio.to_thread(start, **{key: value for key, value in proposal.items() if key != "kind"})
            else:
                result = await asyncio.to_thread(
                    local_video.start, proposal["story"], proposal["seconds"], proposal["style"], proposal["profile"],
                    proposal["reference"], proposal["captions"], None, proposal["reference_clip"],
                    web_references=proposal["web_references"],
                )
        except Exception as exc:
            log.exception("approved video could not be queued")
            return f"I couldn't queue the video. {exc}"
        return f"Video queued. Job ID {result['job_id']}."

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
            import pc_tools

            raw = a.get("path") or ""
            # A bare file name goes to the workspace folder. It used to land in Buddy's own folder, which uninstalling deletes.
            path = pc_tools._path(raw) if raw else await asyncio.to_thread(self._active_file)
            if not path:
                return "Which file? I couldn't work it out from the active window."
            if action == "read_file":
                if not path.is_file():
                    return f"{path} doesn't exist."
                text = path.read_text(encoding="utf-8", errors="replace")
                tail = "" if len(text) <= READ_LIMIT else f"\n... [truncated, {len(text)} chars total]"
                return f"{path} ({len(text.splitlines())} lines):\n{text[:READ_LIMIT]}{tail}"
            if not _is_writable(path):
                return f"Writing to {path} isn't allowed, so nothing was saved. Use just the file name to save it in {pc_tools.DEFAULT_WORK_DIR}."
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
            if not net_policy.url_allowed(target):
                return net_policy.refuse("opening a web page", target)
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

        blocked = net_policy.refuse_program("a PowerShell command")
        if blocked:
            return blocked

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
        mode = a.get("mode") if a.get("mode") in {"auto", "desktop"} else "auto"
        if BUY_INTENT.search(goal):  # research it instead; the buy itself is always the user's
            goal += (" — RESEARCH ONLY: never buy, order, pay, book or add anything to a cart. Find the best option(s) "
                     "with price, seller and the direct link so the user can buy it themselves.")
            return "Note for the user: you won't buy it, you'll find the best option and the link. " + self.agent.start(goal, mode=mode)
        return self.agent.start(goal, mode=mode)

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
