"""Buddy app window: agents, group chats, routines, computer and pages in one desktop workspace.

Opened from the Buddy HUD, the tray menu, or `main.py --workspace`. The Buddy agent runs on the
live BuddyAI runtime (voice, memory, screen, browser research, desktop control), so typed and
spoken turns land in the same conversation. Other agents are local Ollama personas: they chat,
see attached screenshots and files, and work together in group chats, but run no tools.
"""
from __future__ import annotations

import asyncio
import base64
import ctypes
import concurrent.futures
import html
import io
import json
import logging
import math
import os
import random
import re
import string
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from PyQt6.QtCore import QEasingCurve, QObject, QPointF, QPropertyAnimation, QRectF, QSize, Qt, QTimer, pyqtProperty, pyqtSignal
from PyQt6.QtGui import (
    QColor, QCursor, QFont, QFontDatabase, QIcon, QImage, QKeySequence, QPainter, QPainterPath, QPen, QPixmap, QShortcut,
)
from PyQt6.QtWidgets import (
    QAbstractButton, QApplication, QCheckBox, QColorDialog, QComboBox, QDialog, QFileDialog, QFrame, QGraphicsDropShadowEffect,
    QGraphicsOpacityEffect, QGridLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget,
)

from config import ASSISTANT_NAME, AUDIO, DATA_DIR, LLM, VOICE
from core import Status, bus, settings, wake_phrase
import cloud_brain
import fit
import instant
import mcp_catalog
import mcp_client
import net_policy
import pc_tools
import resource_monitor
from mascot import WORKING, GroupMascot, Mascot, bubble_color, mascot_pixmap

BOTS_FILE = DATA_DIR / "workspace_bots.json"
GROUPS_FILE = DATA_DIR / "workspace_groups.json"
PAGES_DIR = DATA_DIR / "pages"
ROUTINES_FILE = DATA_DIR / "routines.json"
CHAT_BACKUPS_FILE = DATA_DIR / "conversation_backups.json"
MAX_STORED = 300
MAX_RENDERED = 150
JARVIS_ID = "jarvis-main"
JARVIS_KEY = f"bot:{JARVIS_ID}"
COLUMN_WIDTH = 760
BOT_PALETTE = ["#3B82F6", "#3EC5A8", "#F5A03C", "#6A6BF5", "#9B5CF6", "#F2622A", "#D9508A", "#F5F5F5"]
GROUP_BUBBLE = "#2C2C2E"
IDLE_STATES = {Status.IDLE, Status.LISTENING, Status.ERROR}
TEXT_SUFFIXES = {".txt", ".md", ".py", ".json", ".csv", ".log", ".js", ".ts", ".html", ".css", ".yaml", ".yml", ".ini"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
STATUS_LOOK = {
    Status.BOOTING: ("Starting", "#8E8E93", True),
    Status.IDLE: ("Ready", "#30D158", False),
    Status.LISTENING: ("Listening", "#30D158", True),
    Status.TRANSCRIBING: ("Transcribing", "#FFD60A", True),
    Status.THINKING: ("Thinking", "#BF5AF2", True),
    Status.ACTING: ("Working", "#FF9F0A", True),
    Status.SPEAKING: ("Speaking", "#0A84FF", True),
    Status.ERROR: ("Needs attention", "#FF453A", False),
}

G = {
    "keyboard": "\ue765",
    "add": "\ue710", "search": "\ue721", "mic": "\ue720", "stop": "\ue71a", "screen": "\ue7f4", "copy": "\ue8c8",
    "info": "\ue946", "routines": "\ue823", "pages": "\ue8a5", "compose": "\ue70f", "people": "\ue716",
    "globe": "\ue774", "calendar": "\ue787", "robot": "\ue99a", "play": "\ue768", "chat": "\ue8bd",
    "attach": "\ue723", "close": "\ue711", "shuffle": "\ue8b1", "voice": "\ue767", "study": "\ue82d",
    "shield": "\uea18", "folder": "\ue8b7", "memory": "\ue7c3", "clock": "\ue823", "code": "\ue943",
}

DEFAULT_BOTS = [
    {"id": JARVIS_ID, "kind": "jarvis", "name": ASSISTANT_NAME, "color": "#3B82F6", "messages": []},
    {
        "id": "decision-helper", "kind": "persona", "name": "Decision Helper", "color": "#9B5CF6",
        "model": LLM.model, "messages": [],
        "instructions": (
            "You help the user make decisions. Ask what matters to them, lay the options side by side with "
            "pros, cons, costs and risks, then give a clear recommendation and what would change it. "
            "Say when you need current facts; the user can ask Buddy to research them."
        ),
    },
    {
        "id": "blender-copilot", "kind": "persona", "name": "Blender Copilot", "color": "#F5A03C",
        "model": LLM.model, "messages": [],
        "instructions": (
            "You are a fast, practical Blender assistant on Windows. Give short step-by-step help, exact "
            "shortcuts, and clean bpy scripts the user can paste into Blender's Text Editor."
        ),
    },
]

SUGGESTIONS = [
    ("globe", "Research a decision", "Compare options with sources", "Research and compare the best options for "),
    ("screen", "Explain my screen", "Look at what I'm working on", "Explain what's on my screen"),
    ("calendar", "Plan a routine", "Briefings and checks on a schedule", "Create a routine that "),
    ("robot", "Do it for me", "Control apps on this PC", "Take control and "),
]

FONT = "Segoe UI"
DISPLAY_FONT = "Segoe UI"
ICON_FONT = "Segoe MDL2 Assets"

CSS = """
QWidget#app { background: @APP@; color: #F5F5F5; font-family: '@FONT@'; font-size: 10.5pt; }
QWidget#sidebar { background: @SIDEBAR@; }
QWidget#main, QScrollArea#inspector { background: #101915; border-left: 1px solid rgba(245,245,245,0.06); }
QWidget#topbar { background: transparent; }
QWidget#windowControls { background: #14221b; border-radius: 8px; }
QWidget#windowControls QPushButton { background: transparent; border-radius: 6px; padding: 2px 8px; }
QWidget#windowControls QPushButton:hover { background: #385344; }
QLabel { background: transparent; }
QLabel#brand { font-family: '@DISPLAY@'; font-size: 13pt; font-weight: 600; }
QLabel#section { color: rgba(245,245,245,0.45); font-size: 8.5pt; font-weight: 600; }
QLabel#groupLabel { color: rgba(219,231,209,0.85); font-size: 10pt; font-weight: 600; }
QLabel#title { font-size: 11pt; font-weight: 600; }
QLabel#muted { color: #d9e4dc; }
QLabel#caption { color: #dce8dc; font-size: 10pt; }
QLabel#largeTitle { font-family: '@DISPLAY@'; font-size: 22pt; font-weight: 600; color: #f5f2e9; }
QLabel#hero { font-family: '@DISPLAY@'; font-size: 24pt; font-weight: 600; }
QLabel#heroSub { font-family: '@DISPLAY@'; font-size: 13pt; color: rgba(245,245,245,0.5); }
QLabel#glyph { font-family: '@ICON@'; font-size: 13pt; color: rgba(245,245,245,0.7); }
QLabel#hint { color: #FFD60A; font-size: 9pt; }
QLabel#speaker { font-size: 9.5pt; font-weight: 600; }
QLabel#kbd { color: rgba(245,245,245,0.4); font-size: 8.5pt; }
QLabel#rowName { color: rgba(245,245,245,0.88); }
QFrame#userBubble { border-radius: 16px; }
QFrame#botBubble { background: #1a2922; border: 1px solid rgba(245,245,245,0.10); border-radius: 16px; }
QFrame#card { background: #1a2922; border: 1px solid rgba(217,232,210,0.12); border-radius: 14px; }
QCheckBox { color: #eef1e8; spacing: 10px; padding: 7px 4px; font-size: 10.5pt; }
QFrame#sep { background: rgba(245,245,245,0.07); border: none; }
QFrame#suggestion { background: transparent; border: 1px solid rgba(245,245,245,0.10); border-radius: 14px; }
QFrame#suggestion:hover { background: rgba(245,245,245,0.05); border-color: rgba(245,245,245,0.18); }
QFrame#composer { background: #1A1A1A; border: 1px solid rgba(245,245,245,0.10); border-radius: 26px; }
QFrame#voiceBar { background: #161616; border: 1px solid rgba(245,245,245,0.10); border-radius: 22px; }
QFrame#palette { background: #1C1C1C; border: 1px solid rgba(245,245,245,0.12); border-radius: 16px; }
QFrame#chip { background: #232323; border: 1px solid rgba(245,245,245,0.08); border-radius: 14px; }
QFrame#navRow { background: transparent; border-radius: 8px; }
QFrame#navRow:hover { background: rgba(245,245,245,0.06); }
QFrame#navRow[selected="true"] { background: rgba(245,245,245,0.10); }
QPlainTextEdit#composerEdit { background: transparent; border: none; padding: 0; font-size: 11pt; }
QLineEdit#paletteEdit { background: transparent; border: none; font-size: 13pt; padding: 6px 2px; }
QLineEdit#flatTitle {
    background: transparent; border: 1px solid transparent; border-radius: 8px;
    font-family: '@DISPLAY@'; font-size: 15pt; font-weight: 600; padding: 2px 6px;
}
QLineEdit#flatTitle:hover { border-color: rgba(245,245,245,0.12); }
QLineEdit#flatTitle:focus { border-color: #3B82F6; background: rgba(245,245,245,0.04); }
QPlainTextEdit, QLineEdit, QComboBox {
    background: rgba(245,245,245,0.05); color: #F5F5F5; border: 1px solid rgba(245,245,245,0.10);
    border-radius: 10px; padding: 6px 8px; selection-background-color: #3B82F6;
}
QPlainTextEdit:focus, QLineEdit:focus, QComboBox:focus { border-color: rgba(59,130,246,0.8); }
QComboBox::drop-down { border: none; width: 22px; }
QComboBox QAbstractItemView {
    background: #232323; border: 1px solid rgba(245,245,245,0.1); outline: none; padding: 4px;
    selection-background-color: rgba(245,245,245,0.12);
}
QPushButton {
    background: rgba(245,245,245,0.08); color: #F5F5F5; border: none; border-radius: 10px;
    padding: 7px 14px; font-weight: 500;
}
QPushButton:hover { background: rgba(245,245,245,0.13); }
QPushButton:disabled { color: rgba(245,245,245,0.3); }
QPushButton#primary { background: #F5F5F5; color: #121212; font-weight: 600; }
QPushButton#primary:hover { background: #DBDBDB; }
QPushButton#destructive { background: transparent; color: #FF453A; }
QPushButton#destructive:hover { background: rgba(255,69,58,0.12); }
QPushButton#endCall { background: #FF453A; color: #FFFFFF; border-radius: 16px; padding: 6px 16px; font-weight: 600; }
QPushButton#endCall:hover { background: #FF6157; }
QPushButton#nav {
    background: transparent; text-align: left; padding: 7px 10px; border-radius: 8px;
    color: rgba(245,245,245,0.85); font-weight: 500;
}
QPushButton#nav:hover { background: rgba(245,245,245,0.06); }
QPushButton#nav:checked { background: rgba(245,245,245,0.10); color: #FFFFFF; }
QPushButton#search {
    background: rgba(245,245,245,0.05); border: 1px solid rgba(245,245,245,0.08); border-radius: 10px; padding: 0;
}
QPushButton#search:hover { background: rgba(245,245,245,0.09); }
QPushButton#icon {
    background: transparent; font-family: '@ICON@'; font-size: 11pt; color: rgba(245,245,245,0.66);
    border-radius: 17px; padding: 0;
}
QPushButton#icon:hover { background: rgba(245,245,245,0.08); color: #FFFFFF; }
QPushButton#icon:checked { background: rgba(245,245,245,0.12); color: #FFFFFF; }
QPushButton#swatch { border-radius: 12px; padding: 0; }
QListWidget { background: transparent; border: none; outline: none; }
QListWidget::item { padding: 6px 8px; border-radius: 8px; color: rgba(245,245,245,0.85); margin: 1px 0; }
QListWidget::item:hover { background: rgba(245,245,245,0.06); }
QListWidget::item:selected { background: rgba(245,245,245,0.10); color: #FFFFFF; }
QListWidget#paletteList::item { padding: 8px 10px; }
QListWidget#paletteList::item:selected { background: rgba(245,245,245,0.12); color: #FFFFFF; }
QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; border: none; }
QScrollBar:vertical { width: 10px; background: transparent; margin: 2px; }
QScrollBar::handle:vertical { background: rgba(245,245,245,0.14); border-radius: 3px; min-height: 30px; }
QScrollBar::handle:vertical:hover { background: rgba(245,245,245,0.26); }
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page { height: 0; background: none; }
QToolTip {
    background: #232323; color: #F5F5F5; border: 1px solid rgba(245,245,245,0.12); border-radius: 6px; padding: 4px 8px;
}
QMenu { background: #232323; border: 1px solid rgba(245,245,245,0.12); border-radius: 12px; padding: 5px; }
QMenu::item { padding: 7px 18px 7px 12px; border-radius: 7px; }
QMenu::item:selected { background: rgba(245,245,245,0.10); }
QMenu::separator { height: 1px; background: rgba(245,245,245,0.08); margin: 4px 6px; }
"""


# ---------------------------------------------------------------------------- data + models
def _load_json(path, default):
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return default


def _save_json(path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _ollama_url(path: str) -> str:
    return f"{LLM.host.rstrip('/')}{path}"


def list_chat_models() -> list[str]:
    try:
        with urllib.request.urlopen(_ollama_url("/api/tags"), timeout=2) as resp:
            names = [m["name"] for m in json.loads(resp.read()).get("models", []) if m.get("name")]
        names = [n for n in names if "embed" not in n]
        if names:
            return names
    except Exception:
        pass
    return [LLM.model]


def ollama_online() -> bool:
    try:
        with urllib.request.urlopen(_ollama_url("/api/tags"), timeout=2):
            return True
    except Exception:
        return False


def capture_screen_b64() -> str | None:
    try:
        import mss
        from PIL import Image

        with mss.mss() as sct:
            shot = sct.grab(sct.monitors[1])
            img = Image.frombytes("RGB", shot.size, shot.rgb)
        img.thumbnail((1280, 720))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80)
        return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return None


def image_file_b64(path: Path) -> str | None:
    try:
        from PIL import Image

        img = Image.open(path).convert("RGB")
        img.thumbnail((1280, 1280))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return None


def clock(ts: float | None) -> str:
    return time.strftime("%I:%M %p", time.localtime(ts)).lstrip("0") if ts else ""


def ident(bot: dict | None) -> str:
    if not bot:
        return "agent"
    return bot.get("look") or bot["id"]


# ---------------------------------------------------------------------------- look and feel
def init_fonts() -> None:
    global FONT, DISPLAY_FONT, ICON_FONT
    fams = set(QFontDatabase.families())
    FONT = next((f for f in ("Aptos", "Segoe UI Variable Text", "Segoe UI") if f in fams), "Segoe UI")
    DISPLAY_FONT = next((f for f in ("Aptos Display", "Segoe UI Variable Display", "Segoe UI") if f in fams), "Segoe UI")
    ICON_FONT = next((f for f in ("Segoe Fluent Icons", "Segoe MDL2 Assets") if f in fams), "Segoe MDL2 Assets")


def apply_backdrop(win: QWidget) -> bool:
    """Dark title bar everywhere on Windows; Mica behind translucent areas on Windows 11."""
    if sys.platform != "win32":
        return False
    try:
        hwnd = int(win.winId())
        dwm = ctypes.windll.dwmapi
        on = ctypes.c_int(1)
        dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(on), ctypes.sizeof(on))
        if sys.getwindowsversion().build < 22621:
            return False

        class Margins(ctypes.Structure):
            _fields_ = [("l", ctypes.c_int), ("r", ctypes.c_int), ("t", ctypes.c_int), ("b", ctypes.c_int)]

        dwm.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(Margins(-1, -1, -1, -1)))
        mica = ctypes.c_int(2)
        return dwm.DwmSetWindowAttribute(hwnd, 38, ctypes.byref(mica), ctypes.sizeof(mica)) == 0
    except Exception:
        return False


def glyph_icon(glyph: str, color: str = "#D8D8DC", px: int = 16) -> QIcon:
    pm = QPixmap(px * 2, px * 2)
    pm.setDevicePixelRatio(2)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    f = QFont(ICON_FONT)
    f.setPixelSize(int(px * 0.85))
    p.setFont(f)
    p.setPen(QColor(color))
    p.drawText(QRectF(0, 0, px, px), Qt.AlignmentFlag.AlignCenter, glyph)
    p.end()
    return QIcon(pm)


def app_icon() -> QIcon:
    return QIcon(mascot_pixmap("buddy", "#F5F5F5", 64))


def rounded(pm: QPixmap, radius: float) -> QPixmap:
    out = QPixmap(pm.size())
    out.setDevicePixelRatio(pm.devicePixelRatio())
    out.fill(Qt.GlobalColor.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    path = QPainterPath()
    dpr = pm.devicePixelRatio()
    path.addRoundedRect(QRectF(0, 0, pm.width() / dpr, pm.height() / dpr), radius, radius)
    p.setClipPath(path)
    p.drawPixmap(0, 0, pm)
    p.end()
    return out


_LINK_STYLE = "color:#459FFE; text-decoration:none"
_HEADING_PT = {1: 15, 2: 13.5, 3: 12}
_BULLETS = ("\u2022", "\u25e6", "\u25aa")
_LIST_RE = re.compile(r"^(\s*)([-*+\u2022]|\d{1,3}[.)])\s+(.*)$")
_RULE_RE = re.compile(r"^\s*(?:([-*_])\s*(?:\1\s*){2,}|[\u2014\u2013]+)\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


def _inline(raw: str) -> str:
    """Escape one line of Markdown and apply inline styles: code, links, bold, italics, strikethrough."""
    keep: list[str] = []

    def stash(html_text: str) -> str:
        keep.append(html_text)
        return f"\x00{len(keep) - 1}\x00"

    s = re.sub(r"`([^`]+)`", lambda m: stash(
        f"<code style=\"background:#232323; font-family:'Cascadia Code','Consolas'\">&nbsp;{html.escape(m.group(1))}&nbsp;</code>"), raw)
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", lambda m: stash(
        f"<a style='{_LINK_STYLE}' href='{html.escape(m.group(2), quote=True)}'>{html.escape(m.group(1))}</a>"), s)
    s = re.sub(r"https?://[^\s<>)\]]+[^\s<>)\].,;:!?'\"]", lambda m: stash(
        f"<a style='{_LINK_STYLE}' href='{html.escape(m.group(0), quote=True)}'>{html.escape(m.group(0))}</a>"), s)
    s = html.escape(s, quote=False)
    s = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: f"<b>{m.group(1) or m.group(2)}</b>", s)
    s = re.sub(r"(?<![\w*])\*(?![\s*])(.+?)(?<![\s*])\*(?![\w*])", r"<i>\1</i>", s)
    s = re.sub(r"(?<![\w])_(?![\s_])(.+?)(?<![\s_])_(?![\w])", r"<i>\1</i>", s)
    s = re.sub(r"~~(.+?)~~", r"<s>\1</s>", s)
    return re.sub(r"\x00(\d+)\x00", lambda m: keep[int(m.group(1))], s)


def _md_blocks(lines: list[str]) -> str:
    out: list[str] = []
    para: list[str] = []

    def flush() -> None:
        if para:
            out.append("<p style='margin-top:0; margin-bottom:10px; line-height:150%'>"
                       + "<br>".join(_inline(x) for x in para) + "</p>")
            para.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        s = line.strip()
        if not s:
            flush()
            i += 1
        elif s.startswith(">"):
            flush()
            quoted = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quoted.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            out.append("<table cellspacing='0' cellpadding='0' style='margin-bottom:10px'><tr>"
                       "<td width='3' bgcolor='#3A3A3A'></td><td width='12'></td>"
                       f"<td style='color:#C8C8C8'>{_md_blocks(quoted)}</td></tr></table>")
        elif _RULE_RE.match(s):
            flush()
            out.append("<table width='100%' cellspacing='0' cellpadding='0' style='margin-top:2px; margin-bottom:12px'>"
                       "<tr><td bgcolor='#2A2A2A' style='font-size:1px'>&nbsp;</td></tr></table>")
            i += 1
        elif m := re.match(r"^(#{1,6})\s+(.*)$", s):
            flush()
            pt = _HEADING_PT.get(len(m.group(1)), 11)
            out.append(f"<p style='margin-top:8px; margin-bottom:6px; font-size:{pt}pt; font-weight:600'>"
                       f"{_inline(m.group(2).strip('# '))}</p>")
            i += 1
        elif s.startswith("|") and i + 1 < len(lines) and _TABLE_SEP_RE.match(lines[i + 1]):
            flush()
            rows = [lines[i]]
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(lines[i])
                i += 1
            cells = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows]
            body = "".join(
                "<tr>" + "".join(
                    f"<td style='padding:6px 12px 6px 0; {'font-weight:600;' if n == 0 else ''}'>{_inline(c)}</td>"
                    for c in row) + "</tr>"
                for n, row in enumerate(cells))
            out.append(f"<table cellspacing='0' style='margin-bottom:10px'>{body}</table>")
        elif m := _LIST_RE.match(line):
            flush()
            depth = min(len(m.group(1).replace("\t", "    ")) // 2, 2)
            marker = m.group(2) if m.group(2)[0].isdigit() else _BULLETS[depth]
            item = [m.group(3)]
            i += 1
            while i < len(lines) and lines[i].strip() and not _LIST_RE.match(lines[i]) \
                    and lines[i].startswith((" ", "\t")):
                item.append(lines[i].strip())
                i += 1
            gap = 4 if i < len(lines) and _LIST_RE.match(lines[i]) else 10
            out.append(f"<table cellspacing='0' cellpadding='0' style='margin-left:{4 + depth * 20}px; margin-bottom:{gap}px'>"
                       f"<tr><td width='20' valign='top' style='color:#9A9A9A'>{html.escape(marker)}</td>"
                       f"<td style='line-height:150%'>{'<br>'.join(_inline(x) for x in item)}</td></tr></table>")
        else:
            para.append(s)
            i += 1
    flush()
    return "".join(out)


def render_md(text: str) -> str:
    """Chat Markdown: code blocks, headings, bullet and numbered lists, quotes, rules, tables, inline styles."""
    out = []
    for i, part in enumerate(text.split("```")):
        if i % 2:
            code = part.split("\n", 1)[1] if "\n" in part else part
            out.append(
                "<table width='100%' cellpadding='12' bgcolor='#161616' style='margin-top:6px; margin-bottom:10px'>"
                "<tr><td><pre style=\"font-family:'Cascadia Code','Consolas'; font-size:9.5pt; color:#E6E6E6\">"
                f"{html.escape(code.rstrip())}</pre></td></tr></table>"
            )
        else:
            out.append(_md_blocks(part.strip("\n").split("\n")))
    return "".join(out)


# ---------------------------------------------------------------------------- small widgets
def icon_button(glyph: str, tip: str, size: int = 34, checkable: bool = False) -> QPushButton:
    b = QPushButton(G[glyph])
    b.setObjectName("icon")
    b.setToolTip(tip)
    b.setFixedSize(size, size)
    b.setCheckable(checkable)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    return b


def label(text: str, name: str = "", wrap: bool = False) -> QLabel:
    lbl = QLabel(text)
    if name:
        lbl.setObjectName(name)
    lbl.setWordWrap(wrap)
    return lbl


def clear_layout(lay) -> None:
    while lay.count():
        item = lay.takeAt(0)
        if item.widget():
            item.widget().hide()
            item.widget().deleteLater()
        elif item.layout():
            clear_layout(item.layout())


class CircleButton(QAbstractButton):
    """Rakazo's round composer buttons: attach (+), voice chat (audio lines), send (arrow up), stop (square)."""

    def __init__(self, kind: str, tip: str, size: int = 34) -> None:
        super().__init__()
        self.kind = kind
        self.fill = "#F5F5F5"
        self.live = False
        self.setFixedSize(size, size)
        self.setToolTip(tip)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self._phase = 0.0
        self._timer = QTimer(self, interval=60)
        self._timer.timeout.connect(self._tick)

    def set_kind(self, kind: str, fill: str | None = None) -> None:
        self.kind = kind
        if fill:
            self.fill = fill
        self.update()

    def set_live(self, live: bool) -> None:
        self.live = live
        self._timer.start() if live else self._timer.stop()
        self.update()

    def _tick(self) -> None:
        self._phase += 0.35
        self.update()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        s = float(self.width())
        inset = 1.2 if self.isDown() else 0.0
        r = QRectF(inset, inset, s - 2 * inset, s - 2 * inset)
        hover = self.underMouse() and self.isEnabled()
        filled = self.kind in ("send", "voice")
        if filled:
            bg = QColor(self.fill) if self.isEnabled() else QColor(245, 245, 245, 34)
            if hover:
                bg = bg.lighter(112)
            p.setPen(Qt.PenStyle.NoPen)
            ink = QColor("#FFFFFF") if self.isEnabled() else QColor(245, 245, 245, 80)
            if self.isEnabled() and QColor(self.fill).lightness() > 200:
                ink = QColor("#121212")
        else:
            bg = QColor("#2A2A2A") if hover else QColor("#232323")
            p.setPen(QPen(QColor(245, 245, 245, 26), 1))
            ink = QColor(245, 245, 245, 230 if hover else 170)
        p.setBrush(bg)
        p.drawEllipse(r.adjusted(0.5, 0.5, -0.5, -0.5))
        c = r.center()
        pen = QPen(ink, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        if self.kind == "plus":
            p.drawLine(QPointF(c.x() - 6, c.y()), QPointF(c.x() + 6, c.y()))
            p.drawLine(QPointF(c.x(), c.y() - 6), QPointF(c.x(), c.y() + 6))
        elif self.kind == "send":
            p.setPen(QPen(ink, 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.drawLine(QPointF(c.x(), c.y() + 6.5), QPointF(c.x(), c.y() - 6.5))
            p.drawLine(QPointF(c.x() - 5.5, c.y() - 1), QPointF(c.x(), c.y() - 6.5))
            p.drawLine(QPointF(c.x() + 5.5, c.y() - 1), QPointF(c.x(), c.y() - 6.5))
        elif self.kind == "voice":
            p.setPen(QPen(ink, 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            heights = [3, 9, 14, 6, 11, 3]
            for i, h in enumerate(heights):
                if self.live:
                    h = 3 + (h - 3) * (0.45 + 0.55 * abs(math.sin(self._phase + i * 0.9)))
                x = c.x() - 7.5 + i * 3
                p.drawLine(QPointF(x, c.y() - h / 2), QPointF(x, c.y() + h / 2))
        elif self.kind == "stop":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(ink)
            p.drawRoundedRect(QRectF(c.x() - 4.5, c.y() - 4.5, 9, 9), 2, 2)
        p.end()


class Switch(QAbstractButton):
    """iOS-style toggle with an animated knob."""

    def __init__(self, checked: bool = False) -> None:
        super().__init__()
        self.setCheckable(True)
        self.setChecked(checked)
        self._knob = 1.0 if checked else 0.0
        self.setFixedSize(42, 24)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._anim = QPropertyAnimation(self, b"knob", self)
        self._anim.setDuration(170)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.toggled.connect(self._animate)

    def _animate(self, on: bool) -> None:
        self._anim.stop()
        self._anim.setStartValue(self._knob)
        self._anim.setEndValue(1.0 if on else 0.0)
        self._anim.start()

    def _get_knob(self) -> float:
        return self._knob

    def _set_knob(self, v: float) -> None:
        self._knob = v
        self.update()

    knob = pyqtProperty(float, _get_knob, _set_knob)

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        off, on = QColor(120, 120, 128, 82), QColor("#30D158")
        t = self._knob
        track = QColor(
            int(off.red() + (on.red() - off.red()) * t), int(off.green() + (on.green() - off.green()) * t),
            int(off.blue() + (on.blue() - off.blue()) * t), int(off.alpha() + (on.alpha() - off.alpha()) * t),
        )
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(track)
        p.drawRoundedRect(QRectF(0, 0, 42, 24), 12, 12)
        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(QRectF(2 + 18 * t, 2, 20, 20))
        p.end()


class StatusDot(QWidget):
    def __init__(self, size: int = 8) -> None:
        super().__init__()
        self._size = size
        self.setFixedSize(size + 8, size + 8)
        self.color = QColor("#8E8E93")
        self.pulse = False
        self._phase = 0.0
        self._timer = QTimer(self, interval=50)
        self._timer.timeout.connect(self._tick)

    def set_state(self, color: str, pulse: bool) -> None:
        self.color = QColor(color)
        self.pulse = pulse
        self._timer.start() if pulse else self._timer.stop()
        self.update()

    def _tick(self) -> None:
        self._phase = (self._phase + 0.12) % (2 * math.pi)
        self.update()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        c = self.width() / 2
        if self.pulse:
            halo = QColor(self.color)
            halo.setAlpha(int(60 + 50 * math.sin(self._phase)))
            p.setBrush(halo)
            p.drawEllipse(QRectF(0, 0, self.width(), self.height()))
        p.setBrush(self.color)
        r = self._size / 2
        p.drawEllipse(QRectF(c - r, c - r, self._size, self._size))
        p.end()


class Clickable(QFrame):
    clicked = pyqtSignal()
    context = pyqtSignal(object)

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        elif e.button() == Qt.MouseButton.RightButton:
            self.context.emit(e.globalPosition().toPoint())


class SuggestionCard(Clickable):
    def __init__(self, glyph: str, title: str, sub: str) -> None:
        super().__init__()
        self.setObjectName("suggestion")
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(72)
        h = QHBoxLayout(self)
        h.setContentsMargins(16, 12, 16, 12)
        h.setSpacing(12)
        h.addWidget(label(G[glyph], "glyph"), 0, Qt.AlignmentFlag.AlignTop)
        v = QVBoxLayout()
        v.setSpacing(2)
        v.addWidget(label(title, "speaker"))
        v.addWidget(label(sub, "caption"))
        h.addLayout(v, 1)


class SidebarRow(Clickable):
    def __init__(self, key: str, avatar: QWidget, name: str) -> None:
        super().__init__()
        self.key = key
        self.setObjectName("navRow")
        self.setProperty("selected", False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setFixedHeight(50)
        h = QHBoxLayout(self)
        h.setContentsMargins(8, 0, 8, 0)
        h.setSpacing(10)
        h.addWidget(avatar)
        self.name = label(name, "rowName")
        h.addWidget(self.name, 1)

    def set_selected(self, on: bool) -> None:
        if self.property("selected") != on:
            self.setProperty("selected", on)
            self.style().unpolish(self)
            self.style().polish(self)


def fade_in(w: QWidget, ms: int = 220) -> None:
    eff = QGraphicsOpacityEffect(w)
    w.setGraphicsEffect(eff)
    anim = QPropertyAnimation(eff, b"opacity", w)
    anim.setDuration(ms)
    anim.setStartValue(0.0)
    anim.setEndValue(1.0)
    anim.setEasingCurve(QEasingCurve.Type.OutCubic)
    anim.finished.connect(lambda: w.setGraphicsEffect(None))
    anim.start()


# ---------------------------------------------------------------------------- chat
class MessageRow(QWidget):
    """Your turns sit in a bubble tinted with the bot's colour; a bot's turn opens with its character and name."""

    def __init__(self, role: str, sender: str, color: str, identity: str, text: str, ts: float | None,
                 bubble: str = GROUP_BUBBLE) -> None:
        super().__init__()
        self.role = role
        self.raw = ""
        self._dots = 0
        self._typing = QTimer(self, interval=320)
        self._typing.timeout.connect(self._tick)
        self.body = QLabel()
        self.body.setWordWrap(True)
        self.body.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        self.body.setTextFormat(Qt.TextFormat.RichText)
        self.body.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.body.setOpenExternalLinks(True)
        if role == "user":
            h = QHBoxLayout(self)
            h.setContentsMargins(0, 0, 0, 0)
            self.bubble = QFrame()
            self.bubble.setObjectName("userBubble")
            self.bubble.setStyleSheet(f"QFrame#userBubble {{ background: {bubble}; }}")
            bv = QVBoxLayout(self.bubble)
            bv.setContentsMargins(16, 10, 16, 10)
            self.body.setStyleSheet("color: #FFFFFF; font-size: 11pt;")
            bv.addWidget(self.body)
            h.addStretch(1)
            h.addWidget(self.bubble)
        else:
            self.bubble = None
            v = QVBoxLayout(self)
            v.setContentsMargins(0, 0, 0, 0)
            v.setSpacing(6)
            head = QHBoxLayout()
            head.setSpacing(8)
            self.mascot = Mascot(identity, color, 34)
            head.addWidget(self.mascot)
            name = label(sender, "speaker")
            name.setStyleSheet(f"color: {color};")
            head.addWidget(name)
            head.addWidget(label(clock(ts), "caption"))
            head.addStretch(1)
            self.copy_btn = icon_button("copy", "Copy", 26)
            self.copy_btn.clicked.connect(lambda: QApplication.clipboard().setText(self.raw))
            pol = self.copy_btn.sizePolicy()
            pol.setRetainSizeWhenHidden(True)
            self.copy_btn.setSizePolicy(pol)
            self.copy_btn.hide()
            head.addWidget(self.copy_btn)
            v.addLayout(head)
            self.body.setStyleSheet("font-size: 11pt;")
            bot_bubble = QFrame()
            bot_bubble.setObjectName("botBubble")
            bubble_layout = QVBoxLayout(bot_bubble)
            bubble_layout.setContentsMargins(16, 12, 16, 12)
            bubble_layout.addWidget(self.body)
            v.addWidget(bot_bubble)
        self.set_text(text)

    def set_text(self, text: str) -> None:
        self.raw = text
        if text:
            self._typing.stop()
            self.body.setText(f"<span style='color:#ffffff'>{html.escape(text).replace(chr(10), '<br>')}</span>" if self.role == "user" else render_md(text))
        else:
            self._tick()
            self._typing.start()

    def _tick(self) -> None:
        self._dots = self._dots % 3 + 1
        dots = "".join("\u25cf" if i < self._dots else "\u25cb" for i in range(3))
        self.body.setText(f"<span style='color:rgba(245,245,245,0.45); letter-spacing:3px'>{dots}</span>")

    def enterEvent(self, e) -> None:
        if self.role != "user" and self.raw:
            self.copy_btn.show()
        super().enterEvent(e)

    def leaveEvent(self, e) -> None:
        if self.role != "user":
            self.copy_btn.hide()
        super().leaveEvent(e)


class ChatView(QScrollArea):
    def __init__(self) -> None:
        super().__init__()
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        inner = QWidget()
        outer = QHBoxLayout(inner)
        outer.setContentsMargins(28, 24, 28, 24)
        outer.addStretch(1)
        self.column = QWidget()
        self.column.setMaximumWidth(COLUMN_WIDTH)
        self.column.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        outer.addWidget(self.column, 100)
        outer.addStretch(1)
        self.lay = QVBoxLayout(self.column)
        self.lay.setContentsMargins(0, 0, 0, 0)
        self.lay.setSpacing(24)
        self.lay.addStretch(1)
        self.setWidget(inner)
        self.rows: list[MessageRow] = []
        self.empty = False

    def clear(self) -> None:
        while self.lay.count() > 1:
            item = self.lay.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()
        self.rows = []
        self.empty = False

    def show_widget(self, w: QWidget) -> None:
        self.clear()
        self.empty = True
        self.lay.insertWidget(0, w)
        fade_in(w, 260)

    def add(self, row: MessageRow, animate: bool = True) -> MessageRow:
        if self.empty:
            self.clear()
        self.lay.insertWidget(self.lay.count() - 1, row)
        self._fit(row)
        self.rows.append(row)
        if animate:
            fade_in(row)
        QTimer.singleShot(0, self.scroll_to_bottom)
        return row

    def _fit(self, row: MessageRow) -> None:
        if row.bubble is not None:
            col = min(COLUMN_WIDTH, self.viewport().width() - 56)
            limit = max(260, int(col * 0.78))
            row.bubble.setMaximumWidth(limit)
            fm = row.body.fontMetrics()
            natural = max((fm.horizontalAdvance(line) for line in row.raw.split("\n")), default=0) + 8
            row.body.setMinimumWidth(min(natural, limit - 32))

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        for r in self.rows:
            self._fit(r)

    def near_bottom(self) -> bool:
        sb = self.verticalScrollBar()
        return sb.maximum() - sb.value() < 120

    def scroll_to_bottom(self) -> None:
        sb = self.verticalScrollBar()
        sb.setValue(sb.maximum())


class Composer(QPlainTextEdit):
    submitted = pyqtSignal()

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("composerEdit")
        self.document().setDocumentMargin(7)
        pal = self.palette()
        pal.setColor(pal.ColorRole.PlaceholderText, QColor(245, 245, 245, 100))
        self.setPalette(pal)
        self.textChanged.connect(self._grow)
        self._grow()

    def keyPressEvent(self, e) -> None:
        if e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not e.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            self.submitted.emit()
            return
        super().keyPressEvent(e)

    def _grow(self) -> None:
        lines = max(1, int(self.document().size().height()))
        want = lines * self.fontMetrics().lineSpacing() + 16
        self.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded if want > 200 else Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.setFixedHeight(max(34, min(want, 200)))


class CommandPalette(QDialog):
    """Ctrl+K: jump to any agent, group or page, or run an action."""

    def __init__(self, parent: QWidget, entries: list[tuple[QIcon, str, object]]) -> None:
        super().__init__(parent, Qt.WindowType.FramelessWindowHint | Qt.WindowType.Dialog)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.entries = entries
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 24, 24, 24)
        card = QFrame()
        card.setObjectName("palette")
        shadow = QGraphicsDropShadowEffect(card)
        shadow.setBlurRadius(48)
        shadow.setOffset(0, 12)
        shadow.setColor(QColor(0, 0, 0, 170))
        card.setGraphicsEffect(shadow)
        outer.addWidget(card)
        v = QVBoxLayout(card)
        v.setContentsMargins(14, 10, 10, 10)
        v.setSpacing(6)
        top = QHBoxLayout()
        top.addWidget(label(G["search"], "glyph"))
        self.edit = QLineEdit()
        self.edit.setObjectName("paletteEdit")
        self.edit.setPlaceholderText("Search agents, groups and actions")
        top.addWidget(self.edit, 1)
        top.addWidget(label("esc", "kbd"))
        v.addLayout(top)
        sep = QFrame()
        sep.setObjectName("sep")
        sep.setFixedHeight(1)
        v.addWidget(sep)
        self.list = QListWidget()
        self.list.setObjectName("paletteList")
        self.list.setIconSize(QSize(20, 20))
        self.list.itemClicked.connect(lambda _it: self._run())
        v.addWidget(self.list, 1)
        self.edit.textChanged.connect(self._filter)
        self.edit.installEventFilter(self)
        self.resize(640, 460)
        self._filter("")

    @staticmethod
    def _matches(query: str, text: str) -> bool:
        it = iter(text.lower())
        return all(ch in it for ch in query.lower() if ch != " ")

    def _filter(self, text: str) -> None:
        self.list.clear()
        for icon, title, cb in self.entries:
            if self._matches(text, title):
                it = QListWidgetItem(icon, title)
                it.setData(Qt.ItemDataRole.UserRole, cb)
                self.list.addItem(it)
        self.list.setCurrentRow(0)

    def eventFilter(self, obj, e) -> bool:
        if obj is self.edit and e.type() == e.Type.KeyPress:
            if e.key() in (Qt.Key.Key_Down, Qt.Key.Key_Up):
                step = 1 if e.key() == Qt.Key.Key_Down else -1
                self.list.setCurrentRow(max(0, min(self.list.count() - 1, self.list.currentRow() + step)))
                return True
            if e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._run()
                return True
        return super().eventFilter(obj, e)

    def _run(self) -> None:
        item = self.list.currentItem()
        self.accept()
        if item is not None:
            QTimer.singleShot(0, item.data(Qt.ItemDataRole.UserRole))

    def open_over(self, parent: QWidget) -> None:
        geo = parent.frameGeometry()
        self.move(geo.x() + (geo.width() - self.width()) // 2, geo.y() + 70)
        self.edit.setFocus()
        self.exec()


def make_card() -> tuple[QFrame, QVBoxLayout]:
    card = QFrame()
    card.setObjectName("card")
    v = QVBoxLayout(card)
    v.setContentsMargins(0, 0, 0, 0)
    v.setSpacing(0)
    return card, v


def card_row(v: QVBoxLayout, title: str, right: QWidget | None = None, sub: str = "", glyph: str = "",
             lead: QWidget | None = None) -> QWidget:
    if v.count():
        wrap = QWidget()
        wh = QHBoxLayout(wrap)
        wh.setContentsMargins(14, 0, 0, 0)
        sep = QFrame()
        sep.setObjectName("sep")
        sep.setFixedHeight(1)
        wh.addWidget(sep)
        v.addWidget(wrap)
    row = QWidget()
    h = QHBoxLayout(row)
    h.setContentsMargins(16, 12, 14, 12)
    h.setSpacing(12)
    if lead is not None:
        h.addWidget(lead)
    elif glyph:
        mix = {"mic": "#e6b782|#b98e70|#211c1f", "globe": "#a5d2b8|#79a9a0|#162622"}.get(glyph, "#cbb5e0|#9b94c8|#211c2d")
        h.addWidget(Mascot(f"settings-{glyph}", mix, 25))
    tv = QVBoxLayout()
    tv.setSpacing(4)
    heading = label(title)
    heading.setWordWrap(True)
    tv.addWidget(heading)
    if sub:
        tv.addWidget(label(sub, "caption", wrap=True))
    h.addLayout(tv, 1)
    if right is not None:
        h.addWidget(right, 0, Qt.AlignmentFlag.AlignVCenter)
    v.addWidget(row)
    return row


def group_label(text: str) -> QLabel:
    lbl = label(text, "groupLabel")
    lbl.setContentsMargins(2, 8, 0, 2)
    return lbl


# ---------------------------------------------------------------------------- main window
class VoiceDropButton(QPushButton):
    file_dropped = pyqtSignal(str)

    def __init__(self):
        super().__init__("Drop an audio clip here or browse")
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if self.isEnabled() and len(urls) == 1 and urls[0].isLocalFile():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if self.isEnabled() and len(urls) == 1 and urls[0].isLocalFile():
            event.acceptProposedAction()
            self.file_dropped.emit(urls[0].toLocalFile())


class WindowControlsHotspot(QWidget):
    """Reveal window controls while the pointer is in the top-right corner."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.controls = QWidget(self)
        self.controls.setObjectName("windowControls")
        self.controls.hide()

    def enterEvent(self, event) -> None:
        self.controls.show()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        # Defer the check so transitions between child buttons do not flicker.
        QTimer.singleShot(0, self._hide_if_pointer_left)
        super().leaveEvent(event)

    def _hide_if_pointer_left(self) -> None:
        if not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
            self.controls.hide()


class WorkspaceWindow(QWidget):
    mcp_catalog_finished = pyqtSignal(str, str)
    bot_routine_requested = pyqtSignal(object)
    voice_import_finished = pyqtSignal(str, str)
    capture_exclusion_changed = pyqtSignal(bool)
    _voice_importing = False
    """The Buddy desktop app: sidebar of agents and groups, chat, and an inspector."""

    stream_started = pyqtSignal(str, str, str)        # key, bot id, sender label
    stream_chunk = pyqtSignal(str, str)               # key, text so far
    stream_finished = pyqtSignal(str, str, str, str)  # key, bot id, sender label, text
    busy_changed = pyqtSignal(str, bool)
    jarvis_event = pyqtSignal(str, object)
    ollama_state = pyqtSignal(bool)
    resource_state = pyqtSignal(object)               # resource_monitor.ResourceSnapshot
    approval_requested = pyqtSignal(object)           # {"text", "bot", "event", "allowed"}
    def __init__(self, jarvis_ref=None, parent=None) -> None:
        super().__init__(parent)
        init_fonts()
        self.setFont(QFont(FONT, 11))
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
        self.setObjectName("app")
        self.setWindowTitle("Buddy")
        self.setWindowIcon(app_icon())
        self.resize(1280, 820)
        self.setMinimumSize(980, 620)
        wants_mica = sys.platform == "win32" and sys.getwindowsversion().build >= 22621
        if wants_mica:
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.mica = apply_backdrop(self) and wants_mica
        self._apply_app_palette(settings.app_palette)

        self.jarvis = jarvis_ref
        self.jarvis_status = Status.IDLE
        self.ollama_ok = True
        self.models = list_chat_models()
        self.bots = self._load_bots()
        self.groups = self._load_groups()
        self.routines: list[dict] = []
        self.jobs: list[dict] = []
        self.live: dict[str, dict] = {}
        self.live_row: MessageRow | None = None
        self.busy: set[str] = set()
        self.cancel: set[str] = set()
        self.attachments: list[dict] = []
        self.deep: set[str] = set()
        self.current_key = JARVIS_KEY
        self._jobs_layout: QVBoxLayout | None = None
        self._rows: list[SidebarRow] = []

        self.mcp_catalog_finished.connect(self._catalog_finished)
        self.bot_routine_requested.connect(self._start_bot_routine)
        self._connect_bot_routines()
        self.stream_started.connect(self._on_stream_started)
        self.stream_chunk.connect(self._on_stream_chunk)
        self.stream_finished.connect(self._on_stream_finished)
        self.approval_requested.connect(self._ask_approval)
        from safety_gate import gate
        gate.set_install_approver(lambda action: self._approved(ASSISTANT_NAME, action, JARVIS_KEY) in {"once", "all"})
        self.busy_changed.connect(self._on_busy_changed)
        self.jarvis_event.connect(self._on_jarvis_event)
        self.ollama_state.connect(self._on_ollama_state)
        self.resource_state.connect(self._on_resource_state)
        resource_monitor.monitor.subscribe(self.resource_state.emit)
        resource_monitor.monitor.start()
        instant.warm()
        for ev in ("user_text", "reply_delta", "reply_reset", "reply_done", "status", "jobs", "routines", "hint", "settings", "first_model"):
            bus.on(ev, lambda payload, e=ev: self.jarvis_event.emit(e, payload))

        self._save_timer = QTimer(self, singleShot=True, interval=500)
        self._save_timer.timeout.connect(self._save_all)
        self._screen_timer = QTimer(self, interval=1500)
        self._screen_timer.timeout.connect(self._refresh_preview)
        self._health_timer = QTimer(self, interval=10000)
        self._health_timer.timeout.connect(self._check_ollama)

        self._build()
        from platform_utils import set_window_capture_excluded
        set_window_capture_excluded(int(self.winId()), bool(settings.hide_from_capture))
        self.capture_exclusion_changed.connect(lambda value: set_window_capture_excluded(int(self.winId()), value))
        bus.on("setting:hide_from_capture", self.capture_exclusion_changed.emit)
        QShortcut(QKeySequence("Ctrl+K"), self, activated=self.open_palette)
        QShortcut(QKeySequence("Ctrl+N"), self, activated=self._new_chat)
        QShortcut(QKeySequence("Ctrl+I"), self, activated=self._toggle_inspector)
        QShortcut(QKeySequence("Ctrl+Alt+X"), self, activated=self._stop_all)
        QShortcut(QKeySequence("Ctrl+Alt+H"), self, activated=lambda: settings.set("hide_from_capture", not settings.hide_from_capture))
        self._fill_sidebar()
        self.select(JARVIS_KEY)
        self._refresh_footer()
        self._check_ollama()
        self._health_timer.start()
        self._first_model_chosen(pc_tools.chat_model())     # it may have been chosen while this window was being built
        if not os.environ.get("BUDDY_NO_SETUP_POPUP"):      # tests: nobody is there to click it away
            QTimer.singleShot(600, self._maybe_show_setup_dialog)

    def set_jarvis(self, jarvis_ref) -> None:
        self.jarvis = jarvis_ref
        self._connect_bot_routines()
        if self.jarvis is not None and getattr(self.jarvis, "client", None) is not None:
            self.jarvis.client.model = pc_tools.chat_model()
        self._refresh_footer()

    def _first_model_chosen(self, model_name: str) -> None:
        """Buddy picked its own first model at start. The other agents would otherwise stay on the tiny default."""
        for b in self._personas():
            if b["model"] == LLM.model and not b.get("model_picked"):
                b["model"] = model_name
        self._save_all()
        self._update_header()

    def _apply_chat_model(self, model_name: str, reasoning_model: str | None = None, coding_model: str | None = None) -> None:
        pc_tools.set_chat_model(model_name)
        if reasoning_model:
            pc_tools.set_routing_setting("reasoning_model", reasoning_model)
        if coding_model:
            pc_tools.set_routing_setting("coding_model", coding_model)
        for b in self.bots:
            b["model"] = model_name
        self._save_all()
        if self.jarvis is not None and getattr(self.jarvis, "client", None) is not None:
            self.jarvis.client.model = model_name
            try:
                import hw_setup

                self.jarvis.client.num_ctx = hw_setup.recommended_num_ctx(hw_setup.detect_specs())
            except Exception:
                pass
            if hasattr(self.jarvis, "brain") and getattr(self.jarvis, "loop", None) is not None:
                # Load it now, so the first question does not wait for it.
                asyncio.run_coroutine_threadsafe(self.jarvis.brain.prime(), self.jarvis.loop)
        self.models = list_chat_models()
        self._update_header()
        self._refresh_footer()
        if self.pages.currentWidget() is self.tools_page:
            self._fill_tools()

    def _maybe_show_setup_dialog(self) -> None:
        import modes

        if not modes.mode_manager.wizard_done():
            self._open_mode_wizard()
        if pc_tools.setup_prompt_shown():
            return
        pc_tools.mark_setup_prompt_shown()
        self._open_setup_dialog()

    def _open_mode_wizard(self) -> None:
        import modes

        dlg = QDialog(self)
        dlg.setWindowTitle("Welcome to BuddyAI — Choose Setup Mode")
        dlg.setMinimumWidth(540)
        lay = QVBoxLayout(dlg)
        lay.setSpacing(10)

        lay.addWidget(label("How will you use this?", "h2"))
        lay.addWidget(label(
            "No sign-up or account required. Everything runs locally on your PC. "
            "You can change Open, Custom, or Developer settings anytime.",
            "caption", wrap=True,
        ))

        picker = QComboBox()
        for m in (modes.SetupMode.OPEN, modes.SetupMode.CUSTOM, modes.SetupMode.DEVELOPER, modes.SetupMode.REGULATED):
            title, _desc = modes.MODE_DESCRIPTIONS[m]
            picker.addItem(title, m.value)
        picker.setCurrentIndex(max(0, picker.findData(modes.mode_manager.mode.value)))
        lay.addWidget(picker)

        desc_lbl = label("", "caption", wrap=True)
        lay.addWidget(desc_lbl)

        def _update_desc() -> None:
            m = modes.SetupMode(picker.currentData())
            _, desc = modes.MODE_DESCRIPTIONS[m]
            pol = modes.preset_for(m)
            details = (
                f"{desc}\n\n"
                f"• Models: {pol.models_policy}  ·  Network/Cloud: {'Allowed (your choice)' if pol.network_cloud_allowed else 'Blocked (offline)'}\n"
                f"• Approvals: {pol.approval_mode}  ·  Audit trail: {pol.audit_trail_mode}"
            )
            desc_lbl.setText(details)

        picker.currentIndexChanged.connect(lambda _: _update_desc())
        _update_desc()

        legal_lbl = label(
            "Privacy & License: BuddyAI collects zero telemetry and requires no account. "
            "Provided under the MIT License without warranty. Regulated mode supports technical controls "
            "for organizational programs, and does not itself certify legal/clinical compliance.",
            "caption", wrap=True,
        )
        lay.addWidget(legal_lbl)

        btns = QHBoxLayout()
        privacy_btn = QPushButton("Privacy && Disclaimers")
        privacy_btn.clicked.connect(self._open_privacy_dialog)
        btns.addWidget(privacy_btn)
        btns.addStretch(1)
        ok_btn = QPushButton("Continue")
        ok_btn.setProperty("accent", True)
        btns.addWidget(ok_btn)
        lay.addLayout(btns)

        def _apply() -> None:
            chosen = modes.SetupMode(picker.currentData())
            ok, msg = modes.mode_manager.set_mode(chosen)
            if not ok:
                QMessageBox.warning(dlg, "Setup Mode", msg)
                return
            self._refresh_mode_badge()
            dlg.accept()

        ok_btn.clicked.connect(_apply)
        dlg.exec()

    def _open_privacy_dialog(self) -> None:
        root = Path(__file__).resolve().parent
        priv = root / "docs" / "PRIVACY_POLICY.md"
        legal = root / "docs" / "LEGAL_AND_CLAIMS.md"
        text = ""
        if priv.is_file():
            text += priv.read_text(encoding="utf-8") + "\n\n---\n\n"
        if legal.is_file():
            text += legal.read_text(encoding="utf-8")
        dlg = QDialog(self)
        dlg.setWindowTitle("BuddyAI Privacy Policy, License & Disclaimers")
        dlg.setMinimumSize(560, 440)
        lay = QVBoxLayout(dlg)
        view = QPlainTextEdit()
        view.setReadOnly(True)
        view.setPlainText(text or "Local-first, zero-telemetry MIT-licensed assistant.")
        lay.addWidget(view)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dlg.accept)
        lay.addWidget(close_btn, 0, Qt.AlignmentFlag.AlignRight)
        dlg.exec()

    def _refresh_mode_badge(self) -> None:
        import modes

        m = modes.mode_manager.mode
        title, _ = modes.MODE_DESCRIPTIONS[m]
        if hasattr(self, "mode_badge"):
            self.mode_badge.setText(f"Mode: {title}")
            if m == modes.SetupMode.REGULATED:
                self.mode_badge.setStyleSheet(
                    "QPushButton { padding: 3px 10px; border-radius: 10px; font-size: 8.5pt; font-weight: 600; "
                    "background: rgba(239,68,68,0.22); border: 1px solid rgba(239,68,68,0.65); color: #FCA5A5; }"
                )
            else:
                self.mode_badge.setStyleSheet(
                    "QPushButton { padding: 3px 10px; border-radius: 10px; font-size: 8.5pt; "
                    "background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.14); color: rgba(245,245,245,0.85); }"
                )

    def _open_setup_dialog(self) -> None:
        import hw_setup

        specs = hw_setup.detect_specs()
        rec = hw_setup.recommend_model(specs)
        installed = pc_tools.installed_models()

        dlg = QDialog(self)
        dlg.setWindowTitle("Buddy Hardware Benchmark & Model Setup")
        dlg.setMinimumWidth(520)
        lay = QVBoxLayout(dlg)
        lay.setSpacing(10)

        lay.addWidget(label(
            f"Detected: {specs.gpu_name} ({specs.vram_gb:.1f} GB VRAM) · "
            f"{specs.ram_gb:.0f} GB RAM · {specs.cpu_cores} CPU threads · ctx {rec.num_ctx}",
            "caption", wrap=True,
        ))
        lay.addWidget(label(f"Recommended tier: {rec.tier}", "h2"))
        bench_lbl = label("Running quick PC benchmark…", "caption", wrap=True)
        lay.addWidget(bench_lbl)
        reason_lbl = label(rec.reason + (f"\n{rec.note}" if rec.note else ""), "caption", wrap=True)
        lay.addWidget(reason_lbl)
        lay.addWidget(label(
            f"Universal safe default: {hw_setup.DEFAULT_UNIVERSAL_MODEL} (runs on any PC). "
            f"Thinking model (only when needed): {rec.reasoning_model}.",
            "caption", wrap=True,
        ))
        if specs.vram_gb < 6 and not cloud_brain.active():
            tip = label("Tip: this PC can also use a free cloud brain for smarter, faster answers. "
                        "Turn it on later in Tools & MCP.", "caption", wrap=True)
            lay.addWidget(tip)

        picker = QComboBox()
        seen: set[str] = set()
        choices: list[tuple[str, str]] = [
            (rec.chat_model, f"{rec.chat_model}  (Suggested fast model for your PC)"),
        ]
        seen.add(rec.chat_model)
        if hw_setup.DEFAULT_UNIVERSAL_MODEL not in seen:
            choices.append((
                hw_setup.DEFAULT_UNIVERSAL_MODEL,
                f"{hw_setup.DEFAULT_UNIVERSAL_MODEL}  (Chat only — runs on every PC)",
            ))
            seen.add(hw_setup.DEFAULT_UNIVERSAL_MODEL)
        for name, desc in hw_setup.MODEL_CATALOG:
            if name not in seen:
                choices.append((name, f"{name}  — {desc}"))
                seen.add(name)
        for name in sorted(installed):
            if name not in seen and "embed" not in name.lower():
                choices.append((name, f"{name}  (Installed)"))
                seen.add(name)
        for model_id, text in choices:
            picker.addItem(text, model_id)
        lay.addWidget(label("Choose your default fast chat model:", "caption"))
        lay.addWidget(picker)
        preset_models = list(dict.fromkeys([rec.chat_model, rec.reasoning_model, rec.coding_model]))
        presets = QCheckBox("Also install the recommended model set")
        presets.setChecked(True)
        presets.setToolTip("Download the recommended chat, reasoning, and coding models for this PC. Models can be large.")
        lay.addWidget(presets)
        lay.addWidget(label("Recommended set: " + ", ".join(preset_models) + ". Downloads may require substantial disk space.", "caption", wrap=True))

        vram_warn = label("", "caption", wrap=True)
        vram_warn.setStyleSheet("color: #f59e0b;")
        lay.addWidget(vram_warn)

        status_lbl = label("", "caption", wrap=True)
        lay.addWidget(status_lbl)

        bar = QProgressBar()
        bar.setRange(0, 100)
        bar.hide()
        lay.addWidget(bar)

        def _update_note() -> None:
            m = picker.currentData()
            est = hw_setup.estimated_model_vram_gb(m)
            if specs.vram_gb >= hw_setup.MIN_VRAM_GB and not hw_setup.model_fits_vram(m, specs):
                vram_warn.setText(
                    f"Heads up: {m} needs ~{est:.1f} GB VRAM, which exceeds your {specs.vram_gb:.1f} GB GPU. "
                    "It will spill into system RAM and respond slowly."
                )
                vram_warn.show()
            else:
                vram_warn.hide()
            if m in installed or f"{m}:latest" in installed:
                status_lbl.setText(f"{m} is already installed (~{est:.1f} GB VRAM). Click Use model to activate it.")
            else:
                status_lbl.setText(f"{m} (~{est:.1f} GB VRAM) will be downloaded via Ollama when you click Install & use.")

        picker.currentIndexChanged.connect(lambda _: _update_note())
        _update_note()

        btns = QHBoxLayout()
        btns.addStretch(1)
        skip_btn = QPushButton("Skip")
        ok_btn = QPushButton("Install && use")
        ok_btn.setProperty("accent", True)
        btns.addWidget(skip_btn)
        btns.addWidget(ok_btn)
        lay.addLayout(btns)

        def _sync_ok_label() -> None:
            m = picker.currentData()
            ok_btn.setText("Use model" if (m in installed or f"{m}:latest" in installed) else "Install && use")

        picker.currentIndexChanged.connect(lambda _: _sync_ok_label())
        _sync_ok_label()
        skip_btn.clicked.connect(dlg.reject)

        class _PullSignals(QObject):
            prog = pyqtSignal(int, str)
            done = pyqtSignal(bool, str)
            bench = pyqtSignal(object)

        sig = _PullSignals(dlg)

        def _on_bench(res: dict) -> None:
            mode_lbl = "live Ollama" if res.get("mode") == "ollama_live" else "hardware micro-benchmark"
            bench_lbl.setText(
                f"Benchmark ({mode_lbl}): {res.get('measured_tier', rec.profile_tier)} tier · "
                f"~{res.get('tokens_per_sec', 0):.1f} tok/s estimated · VRAM-safe ctx {res.get('recommended_num_ctx', rec.num_ctx)}"
            )

        sig.bench.connect(_on_bench)

        def _run_bench() -> None:
            try:
                target = rec.chat_model if (rec.chat_model in installed or f"{rec.chat_model}:latest" in installed) else None
                res = hw_setup.run_install_benchmark(model_name=target, save=True)
                sig.bench.emit(res)
            except Exception as exc:
                sig.bench.emit({"mode": "error", "measured_tier": rec.profile_tier, "tokens_per_sec": 0.0,
                                "recommended_num_ctx": rec.num_ctx, "error": str(exc)})

        threading.Thread(target=_run_bench, daemon=True).start()

        def _on_prog(pct: int, text: str) -> None:
            if pct < 0:
                bar.setRange(0, 0)
            else:
                bar.setRange(0, 100)
                bar.setValue(pct)
            status_lbl.setText(text)

        def _on_done(ok: bool, err: str) -> None:
            if ok:
                chosen = picker.currentData()
                self._apply_chat_model(chosen, rec.reasoning_model, rec.coding_model)
                dlg.accept()
            else:
                bar.hide()
                ok_btn.setEnabled(True)
                skip_btn.setEnabled(True)
                picker.setEnabled(True)
                presets.setEnabled(True)
                status_lbl.setText(f"Install failed: {err}")

        sig.prog.connect(_on_prog)
        sig.done.connect(_on_done)

        def _on_ok() -> None:
            chosen = picker.currentData()
            wanted = list(dict.fromkeys([chosen] + (preset_models if presets.isChecked() else [])))
            missing = [m for m in wanted if m not in installed and f"{m}:latest" not in installed]
            if not missing:
                _on_done(True, "")
                return
            ok_btn.setEnabled(False)
            skip_btn.setEnabled(False)
            picker.setEnabled(False)
            presets.setEnabled(False)
            bar.setRange(0, 0)
            bar.show()
            status_lbl.setText(f"Downloading {chosen}…")

            def _worker() -> None:
                try:
                    for model_name in missing:
                        hw_setup.pull_model(model_name, on_progress=lambda p, s, m=model_name: sig.prog.emit(p, f"{m}: {s}"))
                        installed.add(model_name)
                    sig.done.emit(True, "")
                except Exception as exc:
                    sig.done.emit(False, str(exc))

            threading.Thread(target=_worker, daemon=True).start()

        ok_btn.clicked.connect(_on_ok)
        dlg.exec()

    # ------------------------------------------------------------------ storage
    def _load_bots(self) -> list[dict]:
        bots = _load_json(BOTS_FILE, None) or [dict(b) for b in DEFAULT_BOTS]
        if not any(b.get("id") == JARVIS_ID for b in bots):
            bots.insert(0, dict(DEFAULT_BOTS[0]))
        old_palette = {"#4cc9ff", "#0a84ff", "#8f7cff", "#bf5af2", "#36e07a", "#30d158", "#ff9f43", "#ff9f0a",
                       "#ff6b9a", "#ff375f", "#e6c84a", "#64d2ff"}
        for i, b in enumerate(bots):
            b["kind"] = "jarvis" if b["id"] == JARVIS_ID else "persona"
            if b["kind"] == "jarvis" and b.get("name") == "JARVIS":
                b["name"] = ASSISTANT_NAME          # saved before the assistant was called Buddy
            if b["id"] == "decision-helper" and b.get("instructions"):
                b["instructions"] = b["instructions"].replace("ask JARVIS to", "ask Buddy to")
            if not b.get("color") or b["color"].lower() in old_palette:
                default = next((d["color"] for d in DEFAULT_BOTS if d["id"] == b["id"]), None)
                b["color"] = default or BOT_PALETTE[i % len(BOT_PALETTE)]
            b.setdefault("messages", [])
            if b["kind"] == "persona":
                b.setdefault("model", LLM.model)
                if b["model"] == LLM.model and not b.get("model_picked"):   # nobody chose it, so use what Buddy uses
                    b["model"] = pc_tools.chat_model() or LLM.model
                b.setdefault("instructions", f"You are {b['name']}, a helpful assistant.")
        return bots

    def _load_groups(self) -> list[dict]:
        groups = _load_json(GROUPS_FILE, None)
        if groups is None:
            groups = [{
                "id": "group-team", "name": "Team", "coordinator": True, "messages": [],
                "members": [b["id"] for b in self.bots if b["kind"] == "persona"],
            }]
        for g in groups:
            g.setdefault("messages", [])
            g.setdefault("coordinator", True)
            g["members"] = [m for m in g.get("members", []) if m != JARVIS_ID]
        return groups

    def _save_all(self) -> None:
        for conv in self.bots + self.groups:
            conv["messages"] = conv["messages"][-MAX_STORED:]
        _save_json(BOTS_FILE, self.bots)
        _save_json(GROUPS_FILE, self.groups)

    def _conv(self, key: str) -> dict | None:
        kind, _, cid = key.partition(":")
        pool = self.bots if kind == "bot" else self.groups
        return next((c for c in pool if c["id"] == cid), None)

    def _bot(self, bot_id: str | None) -> dict | None:
        return next((b for b in self.bots if b["id"] == bot_id), None)

    def _personas(self) -> list[dict]:
        return [b for b in self.bots if b["kind"] == "persona"]

    def _group_members(self, group: dict) -> list[dict]:
        by_id = {b["id"]: b for b in self._personas()}
        return [by_id[m] for m in group["members"] if m in by_id]

    def _avatar(self, key: str, size: int) -> QWidget:
        conv = self._conv(key)
        if key.startswith("group:"):
            return GroupMascot([(ident(b), b["color"]) for b in self._group_members(conv)], size)
        return Mascot(ident(conv), conv["color"], size)

    def _bubble_for(self, key: str) -> str:
        if key.startswith("group:"):
            return GROUP_BUBBLE
        return bubble_color(self._conv(key)["color"])

    # ------------------------------------------------------------------ layout
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and event.position().y() <= 50:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton and hasattr(self, "_drag_offset"):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if hasattr(self, "_drag_offset"):
            del self._drag_offset
        super().mouseReleaseEvent(event)

    def _build(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_sidebar())

        self.pages = QStackedWidget()
        self.chat_page = self._build_chat_page()
        from study_ui import StudyPage

        self.routines_page, self.routines_body = self._page_shell("Routines", self._routine_header_buttons())
        self.computer_page, self.computer_body = self._page_shell("Computer", [])
        self.study_page = StudyPage()
        self.tools_page, self.tools_body = self._page_shell("Tools & MCP", self._tools_header_buttons())
        self.settings_page, self.settings_body = self._page_shell("Settings", [])
        self.pages_page, self.pages_body = self._page_shell("Pages", self._pages_header_buttons())
        for w in (self.chat_page, self.routines_page, self.computer_page, self.study_page, self.tools_page, self.settings_page, self.pages_page):
            self.pages.addWidget(w)
        main = QWidget()
        main.setObjectName("main")
        mv = QVBoxLayout(main)
        mv.setContentsMargins(0, 0, 0, 0)
        mv.addWidget(self.pages)
        root.addWidget(main, 1)

        self.inspector = QScrollArea()
        self.inspector.setObjectName("inspector")
        self.inspector.setWidgetResizable(True)
        self.inspector.setFixedWidth(320)
        self.inspector.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.inspector.hide()
        root.addWidget(self.inspector)

        self.window_controls_hotspot = WindowControlsHotspot(self)
        controls = self.window_controls_hotspot.controls
        self.window_controls = controls
        row = QHBoxLayout(controls)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(2)
        for text, tip, callback in (
            ("−", "Minimize", self.showMinimized),
            ("□", "Maximize or restore", self._toggle_maximized),
            ("×", "Hide Buddy (Ctrl+Alt+J to reopen)", self.close),
            ("Quit", "Quit Buddy completely", self._quit_buddy),
        ):
            button = QPushButton(text)
            button.setToolTip(tip)
            button.setAccessibleName(tip)
            button.setFixedHeight(32)
            button.setMinimumWidth(38 if text != "Quit" else 56)
            button.clicked.connect(callback)
            row.addWidget(button)
        controls.adjustSize()
        self.window_controls_hotspot.setFixedSize(controls.width() + 16, controls.height() + 12)
        controls.move(8, 6)
        self._place_window_controls()

    def _apply_app_palette(self, name: str) -> None:
        palettes = {
            "olive": ("#111916", "#17241e", "#101915", "#1a2922", "#f5f2e9", "#dce8dc"),
            "aegean": ("#142a33", "#1b3540", "#132b34", "#223c47", "#f6f4ed", "#dcebea"),
            "terracotta": ("#2a201c", "#392920", "#2a201c", "#46332a", "#fff7ed", "#efdfd1"),
            "black": ("#000000", "#080808", "#000000", "#191919", "#fffef4", "#e0e7dc"),
            "white": ("#f4f3eb", "#e5eae2", "#f4f3eb", "#ffffff", "#15261d", "#33483b"),
        }
        bg, side, main, card, text_color, muted = palettes.get(name, palettes["olive"])
        style = CSS.replace("@FONT@", FONT).replace("@DISPLAY@", DISPLAY_FONT).replace("@ICON@", ICON_FONT)
        style = style.replace("@APP@", bg).replace("@SIDEBAR@", side)
        style = style.replace("#101915", main).replace("#1a2922", card)
        if name == "white":
            style += f"""
                QWidget#app, QWidget#main, QWidget#sidebar, QFrame#card {{ color: {text_color}; }}
                QLabel {{ color: {text_color}; }}
                QLabel#caption, QLabel#muted, QLabel#groupLabel {{ color: {muted}; }}
                QLineEdit, QPlainTextEdit, QComboBox, QPushButton, QCheckBox {{ color: {text_color}; background-color: #e2e9e1; }}
                QLabel#largeTitle, QLabel#hero, QLabel#heroSub, QLabel#title, QLabel#rowName, QLabel#brand, QLabel#speaker {{ color: {text_color}; }}
                QPlainTextEdit#composerEdit, QLineEdit#paletteEdit, QLineEdit#flatTitle {{ color: {text_color}; }}
                QFrame#composer, QFrame#palette, QFrame#voiceBar, QFrame#chip {{ background: #e2e9e1; }}
                QComboBox QAbstractItemView, QMenu {{ background: #ffffff; color: {text_color}; selection-background-color: #c7d8ca; }}
                QPushButton#nav, QPushButton#icon {{ color: {text_color}; }}
                QWidget#windowControls {{ background: #d4e1d5; }}
                QWidget#windowControls QPushButton {{ color: {text_color}; }}
            """
        self.setStyleSheet(style)

    def _place_window_controls(self):
        if hasattr(self, "window_controls"):
            self.window_controls_hotspot.move(self.width() - self.window_controls_hotspot.width(), 0)
            self.window_controls_hotspot.raise_()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place_window_controls()

    def _toggle_maximized(self):
        self.showNormal() if self.isMaximized() else self.showMaximized()

    def _quit_buddy(self):
        self.close()
        QApplication.instance().quit()

    def _section(self, text: str, on_add=None) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(10, 14, 2, 4)
        row.addWidget(label(text, "section"), 1)
        if on_add:
            b = icon_button("add", f"New {text.lower().rstrip('s')}", 24)
            b.clicked.connect(on_add)
            row.addWidget(b)
        return row

    def _build_sidebar(self) -> QWidget:
        side = QWidget()
        side.setObjectName("sidebar")
        side.setFixedWidth(264)
        v = QVBoxLayout(side)
        v.setContentsMargins(12, 14, 12, 12)
        v.setSpacing(4)

        brand = QHBoxLayout()
        brand.setContentsMargins(6, 0, 0, 0)
        brand.setSpacing(8)
        brand.addWidget(Mascot("buddy", "#F5F5F5", 40))
        brand.addWidget(label("Buddy", "brand"), 1)
        compose = icon_button("compose", "New chat (Ctrl+N)", 32)
        compose.clicked.connect(self._new_chat)
        brand.addWidget(compose)
        v.addLayout(brand)
        v.addSpacing(8)

        search = QPushButton()
        search.setObjectName("search")
        search.setFixedHeight(34)
        search.setCursor(Qt.CursorShape.PointingHandCursor)
        sh = QHBoxLayout(search)
        sh.setContentsMargins(10, 0, 10, 0)
        g = label(G["search"], "glyph")
        g.setStyleSheet("font-size: 10pt;")
        sh.addWidget(g)
        sh.addWidget(label("Search", "muted"), 1)
        sh.addWidget(label("Ctrl K", "kbd"))
        for child in search.findChildren(QLabel):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        search.clicked.connect(self.open_palette)
        v.addWidget(search)
        v.addSpacing(6)

        self.nav: dict[str, QPushButton] = {}
        for key, glyph, text in (("routines", "routines", "Routines"), ("computer", "screen", "Computer"),
                                 ("study", "study", "Study"), ("tools", "robot", "Tools && MCP"),
                                 ("pages", "pages", "Pages")):
            b = QPushButton(text)
            b.setObjectName("nav")
            b.setIcon(glyph_icon(G[glyph]))
            b.setIconSize(QSize(16, 16))
            b.setCheckable(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _c=False, k=key: self.show_page(k))
            self.nav[key] = b
            v.addWidget(b)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        holder = QWidget()
        hv = QVBoxLayout(holder)
        hv.setContentsMargins(0, 0, 0, 0)
        hv.setSpacing(2)
        hv.addLayout(self._section("Agents", self._create_agent))
        self.agent_box = QVBoxLayout()
        self.agent_box.setSpacing(2)
        hv.addLayout(self.agent_box)
        hv.addLayout(self._section("Group chats", self._create_group))
        self.group_box = QVBoxLayout()
        self.group_box.setSpacing(2)
        hv.addLayout(self.group_box)
        hv.addStretch(1)
        scroll.setWidget(holder)
        v.addWidget(scroll, 1)

        res_row = QHBoxLayout()
        res_row.setContentsMargins(6, 6, 6, 0)
        res_row.setSpacing(6)
        self.res_label = label("Checking memory\u2026", "caption", wrap=True)
        res_row.addWidget(self.res_label, 1)
        self.pause_btn = QPushButton("Pause")
        self.pause_btn.setMinimumHeight(32)
        self.pause_btn.clicked.connect(self._toggle_pause)
        res_row.addWidget(self.pause_btn)
        self.stop_all_btn = QPushButton("Stop")
        self.stop_all_btn.setToolTip("Stop all running tasks (Ctrl+Alt+X)")
        self.stop_all_btn.setMinimumHeight(32)
        self.stop_all_btn.clicked.connect(self._stop_all)
        res_row.addWidget(self.stop_all_btn)
        v.addLayout(res_row)

        self.res_banner = QWidget()
        self.res_banner.setVisible(False)
        rb = QVBoxLayout(self.res_banner)
        rb.setContentsMargins(6, 4, 6, 0)
        rb.setSpacing(6)
        self.res_reason = label("", "caption", wrap=True)
        rb.addWidget(self.res_reason)
        self.res_override_btn = QPushButton("Override")
        self.res_override_btn.setMinimumHeight(32)
        self.res_override_btn.clicked.connect(self._toggle_override)
        rb.addWidget(self.res_override_btn, 0, Qt.AlignmentFlag.AlignLeft)
        v.addWidget(self.res_banner)

        settings_link = QPushButton("Settings")
        settings_link.setIcon(QIcon(mascot_pixmap("buddy-settings", "#a5d2b8|#d8b690|#142c25", 22)))
        settings_link.clicked.connect(lambda: self.show_page("settings"))
        v.addWidget(settings_link)

        foot = QHBoxLayout()
        foot.setContentsMargins(6, 8, 6, 0)
        foot.setSpacing(6)
        self.foot_dot = StatusDot(7)
        foot.addWidget(self.foot_dot)
        fv = QVBoxLayout()
        fv.setSpacing(0)
        self.foot_title = label("", "")
        self.foot_sub = label("", "caption")
        fv.addWidget(self.foot_title)
        fv.addWidget(self.foot_sub)
        foot.addLayout(fv, 1)
        v.addLayout(foot)
        return side

    def _fill_sidebar(self) -> None:
        clear_layout(self.agent_box)
        clear_layout(self.group_box)
        self._rows = []
        for b in self.bots:
            self._add_row(self.agent_box, f"bot:{b['id']}", b["name"])
        for g in self.groups:
            self._add_row(self.group_box, f"group:{g['id']}", g["name"])
        self._mark_selection()

    def _add_row(self, box: QVBoxLayout, key: str, name: str) -> None:
        row = SidebarRow(key, self._avatar(key, 40), name)
        row.clicked.connect(lambda k=key: self.select(k))
        row.context.connect(lambda pos, k=key: self._row_menu(k, pos))
        box.addWidget(row)
        self._rows.append(row)

    def _row_menu(self, key: str, pos) -> None:
        menu = QMenu(self)
        menu.addAction("Open", lambda: self.select(key))
        menu.addAction("Clear conversation", lambda: (self.select(key), self._new_chat()))
        if key != JARVIS_KEY:
            menu.addSeparator()
            menu.addAction("Delete", lambda: (self.select(key), self._delete_current()))
        menu.exec(pos)

    def _mark_selection(self) -> None:
        on_chat = self.pages.currentWidget() is self.chat_page
        for row in self._rows:
            row.set_selected(on_chat and row.key == self.current_key)

    def _build_chat_page(self) -> QWidget:
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        top = QWidget()
        top.setObjectName("topbar")
        th = QHBoxLayout(top)
        th.setContentsMargins(20, 12, 240, 8)
        th.setSpacing(10)
        self.head_avatar_slot = QHBoxLayout()
        th.addLayout(self.head_avatar_slot)
        tv = QVBoxLayout()
        tv.setSpacing(0)
        self.head_title = label("", "title")
        sub = QHBoxLayout()
        sub.setSpacing(2)
        self.head_dot = StatusDot(6)
        self.head_sub = label("", "caption")
        sub.addWidget(self.head_dot)
        sub.addWidget(self.head_sub, 1)
        tv.addWidget(self.head_title)
        tv.addLayout(sub)
        th.addLayout(tv, 1)
        self.mode_badge = QPushButton("Mode: Open")
        self.mode_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mode_badge.setToolTip("Current BuddyAI setup mode (click to view or switch)")
        self.mode_badge.clicked.connect(self._open_mode_wizard)
        self._refresh_mode_badge()
        th.addWidget(self.mode_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        history_btn = QPushButton("History")
        history_btn.setToolTip("Restore a conversation backup or undo recorded file changes")
        history_btn.clicked.connect(self._history_menu)
        th.addWidget(history_btn)
        self.btn_inspector = icon_button("info", "Details (Ctrl+I)", 32, checkable=True)
        self.btn_inspector.clicked.connect(self._toggle_inspector)
        th.addWidget(self.btn_inspector)
        v.addWidget(top)

        self.chat = ChatView()
        v.addWidget(self.chat, 1)

        self.hint_lbl = label("", "hint")
        self.hint_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint_lbl.hide()
        v.addWidget(self.hint_lbl)

        vw = QHBoxLayout()
        vw.setContentsMargins(28, 4, 28, 6)
        vw.addStretch(1)
        self.voice_bar = QFrame()
        self.voice_bar.setObjectName("voiceBar")
        self.voice_bar.setMaximumWidth(COLUMN_WIDTH)
        self.voice_bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        vh = QHBoxLayout(self.voice_bar)
        vh.setContentsMargins(12, 8, 10, 8)
        vh.setSpacing(12)
        jarvis = self._conv(JARVIS_KEY)
        self.voice_mascot = Mascot(ident(jarvis), jarvis["color"], 44)
        vh.addWidget(self.voice_mascot)
        vt = QVBoxLayout()
        vt.setSpacing(0)
        self.voice_title = label("Voice chat", "speaker")
        self.voice_status = label("Listening", "caption")
        vt.addWidget(self.voice_title)
        vt.addWidget(self.voice_status)
        vh.addLayout(vt, 1)
        interrupt = QPushButton("Interrupt")
        interrupt.clicked.connect(lambda: self.jarvis and self.jarvis.stop())
        vh.addWidget(interrupt)
        end = QPushButton("End")
        end.setObjectName("endCall")
        end.clicked.connect(lambda: self._set_voice_chat(False))
        vh.addWidget(end)
        self.voice_bar.hide()
        vw.addWidget(self.voice_bar, 100)
        vw.addStretch(1)
        v.addLayout(vw)

        wrap = QHBoxLayout()
        wrap.setContentsMargins(28, 6, 28, 20)
        wrap.addStretch(1)
        card = QFrame()
        card.setObjectName("composer")
        card.setMaximumWidth(COLUMN_WIDTH)
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        shadow = QGraphicsDropShadowEffect(card)
        shadow.setBlurRadius(28)
        shadow.setOffset(0, 6)
        shadow.setColor(QColor(0, 0, 0, 130))
        card.setGraphicsEffect(shadow)
        cv = QVBoxLayout(card)
        cv.setContentsMargins(9, 9, 9, 9)
        cv.setSpacing(8)
        self.chips_row = QHBoxLayout()
        self.chips_row.setContentsMargins(4, 2, 4, 0)
        self.chips_row.setSpacing(6)
        cv.addLayout(self.chips_row)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.btn_plus = CircleButton("plus", "Attach")
        self.btn_plus.clicked.connect(self._attach_menu)
        self.composer = Composer()
        self.composer.submitted.connect(self._send)
        self.composer.textChanged.connect(self._update_send_button)
        self.btn_mic = icon_button("mic", "Talk (push to talk)")
        self.btn_mic.clicked.connect(lambda: self.jarvis and self.jarvis.push_to_talk())
        self.btn_think = QPushButton("Think")
        self.btn_think.setCheckable(True)
        self.btn_think.setToolTip("Use deeper reasoning (loads your larger thinking model when needed)")
        self.btn_think.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_think.setFixedHeight(32)
        self.btn_think.setStyleSheet(
            "QPushButton { padding: 0 10px; border-radius: 16px; font-size: 9pt; "
            "border: 1px solid rgba(255,255,255,0.16); background: rgba(255,255,255,0.05); color: rgba(245,245,245,0.8); }"
            "QPushButton:checked { background: rgba(99,102,241,0.35); border-color: rgba(129,140,248,0.85); color: #FFFFFF; font-weight: 600; }"
            "QPushButton:hover { background: rgba(255,255,255,0.12); }"
        )
        self.btn_think.toggled.connect(self._toggle_think)
        self.btn_primary = CircleButton("voice", "Start voice chat")
        self.btn_primary.clicked.connect(self._primary_clicked)
        self.btn_stop = CircleButton("stop", "Stop")
        self.btn_stop.clicked.connect(self._stop_current)
        self.btn_stop.hide()
        bottom = Qt.AlignmentFlag.AlignBottom
        row.addWidget(self.btn_plus, 0, bottom)
        row.addWidget(self.composer, 1)
        row.addWidget(self.btn_think, 0, bottom)
        row.addWidget(self.btn_mic, 0, bottom)
        row.addWidget(self.btn_primary, 0, bottom)
        row.addWidget(self.btn_stop, 0, bottom)
        cv.addLayout(row)
        wrap.addWidget(card, 100)
        wrap.addStretch(1)
        v.addLayout(wrap)
        return page

    def _page_shell(self, title: str, buttons: list[QPushButton]) -> tuple[QWidget, QVBoxLayout]:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        inner = QWidget()
        outer = QHBoxLayout(inner)
        outer.setContentsMargins(36, 28, 36, 28)
        outer.addStretch(1)
        col = QWidget()
        col.setMaximumWidth(720)
        col.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        outer.addWidget(col, 100)
        outer.addStretch(1)
        v = QVBoxLayout(col)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(10)
        head = QHBoxLayout()
        head.addWidget(label(title, "largeTitle"), 1)
        for b in buttons:
            head.addWidget(b)
        v.addLayout(head)
        v.addSpacing(6)
        body = QVBoxLayout()
        body.setSpacing(10)
        v.addLayout(body)
        v.addStretch(1)
        scroll.setWidget(inner)
        return scroll, body

    def _routine_header_buttons(self) -> list[QPushButton]:
        new = QPushButton("New routine")
        new.setObjectName("primary")
        new.clicked.connect(self._new_routine_dialog)
        return [new]

    def _pages_header_buttons(self) -> list[QPushButton]:
        folder = QPushButton("Open folder")
        folder.clicked.connect(lambda: (PAGES_DIR.mkdir(parents=True, exist_ok=True), pc_tools.open_app_or_url(str(PAGES_DIR))))
        new = QPushButton("New page")
        new.setObjectName("primary")
        new.clicked.connect(self._create_page)
        return [folder, new]

    def _tools_header_buttons(self) -> list[QPushButton]:
        imp = QPushButton("Import JSON")
        imp.clicked.connect(self._import_mcp_dialog)
        add = QPushButton("Add MCP server")
        add.setObjectName("primary")
        add.clicked.connect(self._add_mcp_dialog)
        return [imp, add]

    # ------------------------------------------------------------------ navigation
    def show_page(self, name: str) -> None:
        target = {"routines": self.routines_page, "computer": self.computer_page, "study": self.study_page,
                  "tools": self.tools_page, "settings": self.settings_page, "pages": self.pages_page}[name]
        self.pages.setCurrentWidget(target)
        for k, b in self.nav.items():
            b.setChecked(k == name)
        self.inspector.hide()
        self._mark_selection()
        self._screen_timer.stop()
        {"routines": self._fill_routines, "computer": self._fill_computer, "study": self.study_page.refresh,
         "tools": self._fill_tools, "settings": self._fill_settings, "pages": self._fill_pages}[name]()
        fade_in(target, 180)

    def select(self, key: str) -> None:
        conv = self._conv(key)
        if conv is None:
            key, conv = JARVIS_KEY, self._conv(JARVIS_KEY)
        if key != self.current_key:
            self.attachments = []
        self.current_key = key
        self._update_think_button()
        self._fill_chips()
        self._screen_timer.stop()
        self.pages.setCurrentWidget(self.chat_page)
        for b in self.nav.values():
            b.setChecked(False)
        self._mark_selection()

        clear_layout(self.head_avatar_slot)
        self.head_avatar_slot.addWidget(self._avatar(key, 46))
        self.head_title.setText(conv["name"])
        is_group = key.startswith("group:")
        is_jarvis = conv.get("kind") == "jarvis"
        self.btn_mic.setVisible(is_jarvis)
        self.composer.setPlaceholderText(
            "Message the group \u2014 @name asks one member" if is_group else f"Message {conv['name']}"
        )
        jarvis = self._conv(JARVIS_KEY)
        self.voice_mascot.set_identity(ident(jarvis), jarvis["color"])
        self._update_header()
        self._render()
        if self.inspector.isVisible():
            self._build_inspector()
        self._update_send_button()
        self._sync_voice_chat()
        self.composer.setFocus()

    def _toggle_inspector(self) -> None:
        if self.pages.currentWidget() is not self.chat_page:
            return
        show = not self.inspector.isVisible()
        if show:
            self._build_inspector()
        self.inspector.setVisible(show)
        self.btn_inspector.setChecked(show)

    def _update_header(self) -> None:
        conv = self._conv(self.current_key)
        if self.current_key.startswith("group:"):
            names = [b["name"] for b in self._group_members(conv)]
            self.head_dot.hide()
            self.head_sub.setText(", ".join(names) or "No members yet")
        elif conv.get("kind") == "jarvis":
            text, color, pulse = self._jarvis_look()
            self.head_dot.show()
            self.head_dot.set_state(color, pulse)
            self.head_sub.setText(text)
        else:
            busy = self.current_key in self.busy
            self.head_dot.show()
            self.head_dot.set_state("#30D158" if self.ollama_ok else "#FF453A", busy)
            reach = "Uses this PC and the web" if conv.get("pc_access", True) else "Chat only"
            self.head_sub.setText(f"{conv.get('model', LLM.model)} \u00b7 {'Working' if busy else reach}")

    def _jarvis_look(self) -> tuple[str, str, bool]:
        if self.jarvis is None:
            return "Not running", "#8E8E93", False
        return STATUS_LOOK.get(self.jarvis_status, (str(self.jarvis_status).title(), "#8E8E93", False))

    def _refresh_footer(self) -> None:
        text, color, pulse = self._jarvis_look()
        self.foot_dot.set_state(color, pulse)
        self.foot_title.setText(f"{self._conv(JARVIS_KEY)['name']} \u00b7 {text}")
        if cloud_brain.active():
            self.foot_sub.setText(f"{cloud_brain.label()} \u00b7 {pc_tools.chat_model()} offline")
        else:
            self.foot_sub.setText(f"{pc_tools.chat_model()} \u00b7 {'on this PC' if self.ollama_ok else 'Ollama offline'}")

    def _on_resource_state(self, snap: resource_monitor.ResourceSnapshot) -> None:
        if snap.vram_total_mib > 0:
            v_used = snap.vram_used_mib / 1024.0
            v_tot = snap.vram_total_mib / 1024.0
            self.res_label.setText(f"VRAM {v_used:.1f}/{v_tot:.0f} GB \u00b7 RAM {snap.ram_pct:.0f}%")
        else:
            self.res_label.setText(f"RAM {snap.ram_used_gb:.1f}/{snap.ram_total_gb:.0f} GB ({snap.ram_pct:.0f}%)")
        self.pause_btn.setText("Resume" if snap.paused else "Pause")
        if snap.paused:
            self.res_reason.setText("Paused \u00b7 models unloaded")
            self.res_override_btn.setVisible(False)
            self.res_banner.setVisible(True)
        elif snap.override:
            self.res_reason.setText("Override on \u00b7 keeping full model")
            self.res_override_btn.setText("Auto")
            self.res_override_btn.setVisible(True)
            self.res_banner.setVisible(True)
        elif snap.downshifted and snap.reason:
            self.res_reason.setText(snap.reason)
            self.res_override_btn.setText("Override")
            self.res_override_btn.setVisible(True)
            self.res_banner.setVisible(True)
        elif snap.bg_paused and snap.ram_pct >= resource_monitor.HIGH_RAM_PCT:
            self.res_reason.setText("RAM nearly full \u00b7 background jobs paused")
            self.res_override_btn.setVisible(False)
            self.res_banner.setVisible(True)
        else:
            self.res_banner.setVisible(False)

    def _toggle_pause(self) -> None:
        resource_monitor.monitor.set_paused(not resource_monitor.monitor.paused)

    def _toggle_override(self) -> None:
        snap = resource_monitor.monitor.snapshot
        resource_monitor.monitor.set_override(not snap.override)

    def _stop_all(self) -> None:
        """Stop all active streams and agent jobs (Ctrl+Alt+X or sidebar Stop button)."""
        for k in list(self.busy):
            self.cancel.add(k)
        if self.jarvis is not None:
            self.jarvis.stop()

    # ------------------------------------------------------------------ voice chat
    def _voice_active(self) -> bool:
        return bool(settings.mic_enabled and not settings.wake_word_required)

    def _set_voice_chat(self, on: bool) -> None:
        if on:
            settings.set("mic_enabled", True)
            settings.set("tts_enabled", True)
            settings.set("wake_word_required", False)
            if self.jarvis is not None:
                self.jarvis.push_to_talk()
        else:
            settings.set("wake_word_required", True)
            if self.jarvis is not None:
                self.jarvis.stop()
        self._sync_voice_chat()
        self._update_send_button()

    def _sync_voice_chat(self) -> None:
        active = self._voice_active()
        show = active and self.current_key == JARVIS_KEY
        self.voice_bar.setVisible(show)
        if show:
            text, _color, _pulse = self._jarvis_look()
            listening = self.jarvis_status in (Status.IDLE, Status.LISTENING)
            self.voice_status.setText("Listening \u2014 just talk" if listening else text)

    # ------------------------------------------------------------------ inspector
    def _build_inspector(self) -> None:
        body = QWidget()
        v = QVBoxLayout(body)
        v.setContentsMargins(18, 22, 18, 20)
        v.setSpacing(8)
        key = self.current_key
        conv = self._conv(key)
        self._jobs_layout = None

        head = QVBoxLayout()
        head.setSpacing(6)
        av_row = QHBoxLayout()
        av_row.addStretch(1)
        av_row.addWidget(self._avatar(key, 76))
        av_row.addStretch(1)
        head.addLayout(av_row)
        head.addSpacing(4)
        name = QLineEdit(conv["name"])
        name.setObjectName("flatTitle")
        name.setAlignment(Qt.AlignmentFlag.AlignCenter)
        name.editingFinished.connect(lambda: self._rename(key, name.text()))
        head.addWidget(name)
        is_group = key.startswith("group:")
        kind = "Group chat" if is_group else ("Your agent" if conv.get("kind") == "jarvis" else "Chat agent")
        k = label(kind, "caption")
        k.setAlignment(Qt.AlignmentFlag.AlignCenter)
        head.addWidget(k)
        v.addLayout(head)
        v.addSpacing(6)

        if not is_group:
            edit_look = QPushButton("Edit avatar")
            edit_look.setToolTip("Show or hide avatar colors and character options")
            edit_look.setCheckable(True)
            edit_look.setFixedWidth(112)
            look_options = QWidget()
            look_layout = QVBoxLayout(look_options)
            look_layout.setContentsMargins(0, 0, 0, 0)
            self._inspector_look(look_layout, conv)
            look_options.hide()
            edit_look.setChecked(bool(getattr(self, "_avatar_edit_open", False)))
            look_options.setVisible(edit_look.isChecked())
            edit_look.toggled.connect(look_options.setVisible)
            edit_look.toggled.connect(lambda on: setattr(self, "_avatar_edit_open", on))
            v.addWidget(edit_look, 0, Qt.AlignmentFlag.AlignHCenter)
            v.addWidget(look_options)
        if conv.get("kind") == "jarvis":
            self._inspector_jarvis(v)
        elif is_group:
            self._inspector_group(v, conv)
        else:
            self._inspector_persona(v, conv)
        v.addStretch(1)
        self.inspector.setWidget(body)

    def _inspector_look(self, v: QVBoxLayout, conv: dict) -> None:
        from mascot import COLOR_MIXES

        v.addWidget(group_label("Look"))
        sw = QHBoxLayout()
        sw.setSpacing(7)
        for c in BOT_PALETTE:
            b = QPushButton()
            b.setObjectName("swatch")
            b.setFixedSize(24, 24)
            ring = "#FFFFFF" if c.lower() == conv["color"].lower() else "rgba(245,245,245,0.12)"
            b.setStyleSheet(f"background: {c}; border: 2px solid {ring};")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _c=False, col=c: self._recolor(col))
            sw.addWidget(b)
        sw.addStretch(1)
        v.addLayout(sw)

        v.addWidget(group_label("Color mixes"))
        mix_row_1 = QHBoxLayout()
        mix_row_2 = QHBoxLayout()
        mix_row_1.setSpacing(7)
        mix_row_2.setSpacing(7)
        for idx, (mname, c1, c2, c3) in enumerate(COLOR_MIXES):
            mix_spec = f"{c1}|{c2}|{c3}"
            mb = QPushButton()
            mb.setObjectName("swatch")
            mb.setFixedSize(26, 24)
            mb.setToolTip(mname)
            active = conv["color"].lower() in (mname.lower(), mix_spec.lower())
            ring = "#FFFFFF" if active else "rgba(245,245,245,0.15)"
            mb.setStyleSheet(
                f"background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 {c1}, stop:0.55 {c2}, stop:1 {c3}); "
                f"border: 2px solid {ring}; border-radius: 6px;"
            )
            mb.setCursor(Qt.CursorShape.PointingHandCursor)
            mb.clicked.connect(lambda _c=False, m=mix_spec: self._recolor(m))
            (mix_row_1 if idx < 5 else mix_row_2).addWidget(mb)
        mix_row_1.addStretch(1)
        mix_row_2.addStretch(1)
        v.addLayout(mix_row_1)
        v.addLayout(mix_row_2)

        custom_mix = QPushButton("Custom color mix…")

        def _pick_custom_mix():
            c1 = QColorDialog.getColor(QColor("#60A5FA"), self, "Pick primary creature color")
            if not c1.isValid():
                return
            c2 = QColorDialog.getColor(c1.lighter(130), self, "Pick secondary/accent color")
            if not c2.isValid():
                return
            c3 = c1.darker(160)
            self._recolor(f"{c1.name()}|{c2.name()}|{c3.name()}")

        custom_mix.clicked.connect(_pick_custom_mix)
        v.addWidget(custom_mix)

        shuffle = QPushButton("New character")
        shuffle.setIcon(glyph_icon(G["shuffle"]))
        shuffle.clicked.connect(self._shuffle_look)
        v.addWidget(shuffle)

    def _inspector_jarvis(self, v: QVBoxLayout) -> None:
        v.addWidget(group_label("Abilities"))
        card, cv = make_card()
        for glyph, title in (("mic", "Voice and wake word"), ("screen", "Sees your screen"),
                             ("globe", "Researches the web"), ("robot", "Controls apps on this PC"),
                             ("calendar", "Runs routines"), ("chat", "Remembers you")):
            card_row(cv, title, glyph=glyph)
        v.addWidget(card)
        v.addWidget(group_label("Agent jobs"))
        jobs_card, self._jobs_layout = make_card()
        v.addWidget(jobs_card)
        self._fill_jobs()

    def _fill_jobs(self) -> None:
        lay = self._jobs_layout
        if lay is None:
            return
        try:
            clear_layout(lay)
        except RuntimeError:
            self._jobs_layout = None
            return
        if not self.jobs:
            card_row(lay, "No jobs running", sub="Ask for something that takes a while and it shows up here.")
            return
        for j in self.jobs:
            status = str(j.get("status") or j.get("state") or "running").title()
            stop = icon_button("stop", "Stop this job", 28)
            jid = j.get("id")
            stop.clicked.connect(lambda _c=False, i=jid: self.jarvis and self.jarvis.stop_job(i))
            card_row(lay, str(j.get("goal", ""))[:90], stop, sub=f"Job {jid} \u00b7 {status}")

    def _inspector_persona(self, v: QVBoxLayout, conv: dict) -> None:
        v.addWidget(group_label("Model"))
        model = QComboBox()
        model.addItems(self.models)
        if model.findText(conv["model"]) < 0:
            model.addItem(conv["model"])
        model.setCurrentText(conv["model"])
        model.currentTextChanged.connect(lambda m: self._persona_changed(model=m, model_picked=True))
        v.addWidget(model)
        v.addWidget(group_label("Access"))
        card, cv = make_card()
        pc = Switch(bool(conv.get("pc_access", True)))
        pc.toggled.connect(lambda on: self._persona_changed(pc_access=on))
        card_row(cv, "Full PC, web & MCP access", pc, glyph="screen",
                 sub="Read/write/edit files, run PowerShell, open apps, search the web, and use connected MCP servers.")
        v.addWidget(card)
        v.addWidget(group_label("Instructions"))
        instr = QPlainTextEdit(conv.get("instructions", ""))
        instr.setMinimumHeight(200)
        instr.textChanged.connect(lambda: self._persona_changed(instructions=instr.toPlainText()))
        v.addWidget(instr)
        v.addSpacing(10)
        delete = QPushButton("Delete agent")
        delete.setObjectName("destructive")
        delete.clicked.connect(self._delete_current)
        v.addWidget(delete)

    def _inspector_group(self, v: QVBoxLayout, conv: dict) -> None:
        v.addWidget(group_label("Members"))
        card, cv = make_card()
        for b in self._personas():
            sw = Switch(b["id"] in conv["members"])
            sw.toggled.connect(lambda on, bid=b["id"]: self._toggle_member(bid, on))
            card_row(cv, b["name"], sw, sub=b.get("model", ""), lead=Mascot(ident(b), b["color"], 26))
        if not self._personas():
            card_row(cv, "No chat agents yet", sub="Create one with + next to Agents.")
        v.addWidget(card)
        v.addWidget(group_label("Teamwork"))
        card2, cv2 = make_card()
        coord = Switch(bool(conv.get("coordinator", True)))
        coord.toggled.connect(self._group_changed)
        card_row(cv2, "Lead plans and sums up", coord, sub="The first member splits the work, then combines the answers.")
        v.addWidget(card2)
        v.addSpacing(10)
        delete = QPushButton("Delete group")
        delete.setObjectName("destructive")
        delete.clicked.connect(self._delete_current)
        v.addWidget(delete)

    # ------------------------------------------------------------------ chat rendering
    def _speaker(self, conv: dict, m: dict) -> tuple[str, str, str]:
        """Name, colour and character identity of the bot that wrote a message."""
        sent_by = m.get("sender") or ""
        bot = self._bot(m.get("bot_id")) or next(
            (b for b in sorted(self.bots, key=lambda b: -len(b["name"])) if sent_by.startswith(b["name"])), None
        )
        if bot is None and conv.get("kind") in ("jarvis", "persona"):
            bot = conv
        sender = m.get("sender") or (bot["name"] if bot else conv["name"])
        if bot is None:
            return sender, m.get("color") or "#8E8E93", sender
        if m.get("sender") and m["sender"].startswith(bot["name"]):
            sender = bot["name"] + m["sender"][len(bot["name"]):]
        else:
            sender = bot["name"]
        return sender, bot["color"], ident(bot)

    def _make_row(self, key: str, conv: dict, m: dict, text: str | None = None) -> MessageRow:
        content = m.get("content", "") if text is None else text
        if m.get("role") == "user":
            row = MessageRow("user", "You", "", "", content, m.get("ts"), self._bubble_for(key))
        else:
            sender, color, identity = self._speaker(conv, m)
            row = MessageRow("assistant", sender, color, identity, content, m.get("ts") or time.time())
        # Live streaming rows are not stored messages and cannot be edited or rewound.
        if any(item is m for item in conv.get("messages", [])):
            for widget in (row, row.body):
                widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
                widget.customContextMenuRequested.connect(lambda pos, w=widget: self._message_menu(key, m, w.mapToGlobal(pos)))
            row.setToolTip("Right-click to edit this message or rewind this conversation")
        return row

    def _archive_chat(self, key: str, conv: dict, reason: str) -> None:
        backups = _load_json(CHAT_BACKUPS_FILE, [])
        if not isinstance(backups, list):
            raise ValueError("Conversation backup file is not valid.")
        backups.append({"key": key, "name": conv.get("name", "Chat"), "time": time.time(),
                        "reason": reason, "messages": conv.get("messages", [])})
        _save_json(CHAT_BACKUPS_FILE, backups)

    def _message_menu(self, key: str, message: dict, pos) -> None:
        menu = QMenu(self)
        menu.addAction("Edit message…", lambda: self._edit_message(key, message))
        menu.addAction("Rewind chat to here…", lambda: self._rewind_chat(key, message))
        menu.exec(pos)

    def _edit_message(self, key: str, message: dict) -> None:
        conv = self._conv(key)
        if not conv or key in self.busy or not any(m is message for m in conv["messages"]):
            self._show_hint("Wait for this conversation to finish before editing it.")
            return
        value, ok = QInputDialog.getMultiLineText(self, "Edit message", "Edit the saved text (this does not rerun the bot):", message.get("content", ""))
        if not ok or value == message.get("content", ""):
            return
        try:
            self._archive_chat(key, conv, "Before message edit")
            message["content"] = value
            message["edited"] = True
            self._save_all()
            self._render()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Edit message", f"Could not save a backup: {exc}")

    def _rewind_chat(self, key: str, message: dict) -> None:
        conv = self._conv(key)
        if not conv or key in self.busy:
            self._show_hint("Wait for this conversation to finish before rewinding it.")
            return
        index = next((i for i, m in enumerate(conv["messages"]) if m is message), -1)
        if index < 0:
            return
        count = len(conv["messages"]) - index - 1
        if not count:
            self._show_hint("This is already the latest message.")
            return
        if QMessageBox.question(self, "Rewind conversation", f"Remove {count} later message(s) from this chat? A restorable conversation backup will be saved. This will not undo files, web actions, or other PC activity.") != QMessageBox.StandardButton.Yes:
            return
        try:
            self._archive_chat(key, conv, "Before chat rewind")
            conv["messages"] = conv["messages"][:index + 1]
            self._save_all()
            self._render()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Rewind conversation", f"Could not save a backup: {exc}")

    def _history_menu(self) -> None:
        menu = QMenu(self)
        menu.addAction("Restore conversation backup…", self._restore_chat_backup)
        menu.addAction("Undo recorded file changes…", self._file_history)
        menu.exec(QCursor.pos())

    def _restore_chat_backup(self) -> None:
        key = self.current_key
        conv = self._conv(key)
        backups = _load_json(CHAT_BACKUPS_FILE, [])
        choices = [b for b in backups if isinstance(b, dict) and b.get("key") == key]
        if not choices:
            QMessageBox.information(self, "Conversation history", "No saved backups for this chat. Right-click a message to edit or rewind it.")
            return
        labels = [f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(b['time']))} — {b['reason']} ({i + 1})" for i, b in enumerate(choices)]
        selected, ok = QInputDialog.getItem(self, "Conversation history", "Choose a backup:", labels, len(labels) - 1, False)
        if not ok or not conv:
            return
        if key in self.busy:
            self._show_hint("Wait for the conversation to finish before restoring it.")
            return
        if QMessageBox.question(self, "Restore conversation", "Replace the current chat with this backup? The current chat will be saved first. Files and web actions are unaffected.") != QMessageBox.StandardButton.Yes:
            return
        try:
            self._archive_chat(key, conv, "Before backup restore")
            conv["messages"] = choices[labels.index(selected)]["messages"]
            self._save_all()
            self._render()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Restore conversation", str(exc))

    def _file_history(self) -> None:
        from safety_gate import gate
        records = gate.undo_mgr.list_undo(limit=100)
        if not records:
            QMessageBox.information(self, "File history", "No recorded file changes are available to undo.")
            return
        labels = [f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(r['created_at']))} — {r['action']} — {r['path']} ({i + 1})" for i, r in enumerate(records)]
        chosen, ok = QInputDialog.getItem(self, "File history", "Undo this change and all newer recorded file changes:", labels, 0, False)
        if not ok:
            return
        target = labels.index(chosen)
        selected = records[:target + 1]
        preview = "\n".join(f"• {r['action']}: {r['path']}" + (f" → {r['dest_path']}" if r.get('dest_path') else "") for r in selected)
        if QMessageBox.question(self, "Confirm file undo", f"Undo these {len(selected)} recorded change(s), newest first?\n\n{preview}\n\nUndo stops if a file changed later. Unrecorded changes, browser actions and shell commands cannot be rewound. Earlier undos may already have applied if a later one fails.") != QMessageBox.StandardButton.Yes:
            return
        current = gate.undo_mgr.list_undo(limit=100)
        if [r['op_id'] for r in current[:len(selected)]] != [r['op_id'] for r in selected]:
            QMessageBox.warning(self, "File history", "File history changed. Open it again to review the latest changes.")
            return
        results = []
        for r in selected:
            outcome = gate.undo_mgr.undo(r["op_id"])
            results.append(outcome)
            if not outcome.startswith("Undid "):
                break
        QMessageBox.information(self, "File undo results", "\n".join(results))

    def _hero(self, key: str, conv: dict) -> QWidget:
        box = QWidget()
        v = QVBoxLayout(box)
        v.setContentsMargins(0, 64, 0, 0)
        v.setSpacing(8)
        av_row = QHBoxLayout()
        av_row.addStretch(1)
        av_row.addWidget(self._avatar(key, 84))
        av_row.addStretch(1)
        v.addLayout(av_row)
        v.addSpacing(8)
        is_group = key.startswith("group:")
        if conv.get("kind") == "jarvis":
            hour = time.localtime().tm_hour
            greet = "Good morning" if hour < 12 else "Good afternoon" if hour < 18 else "Good evening"
            title, sub = greet, "What should we work on?"
        elif is_group:
            title, sub = conv["name"], ", ".join(b["name"] for b in self._group_members(conv)) or "No members yet"
        else:
            title, sub = conv["name"], conv.get("model", LLM.model)
        t = label(title, "hero")
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        s = label(sub, "heroSub")
        s.setAlignment(Qt.AlignmentFlag.AlignCenter)
        v.addWidget(t)
        v.addWidget(s)
        if conv.get("kind") == "jarvis":
            v.addSpacing(26)
            grid = QGridLayout()
            grid.setSpacing(12)
            for i, (glyph, title, sub, prompt) in enumerate(SUGGESTIONS):
                card = SuggestionCard(glyph, title, sub)
                card.clicked.connect(lambda p=prompt: self._prefill_jarvis(p))
                grid.addWidget(card, i // 2, i % 2)
            v.addLayout(grid)
        return box

    def _render(self) -> None:
        key = self.current_key
        conv = self._conv(key)
        self.live_row = None
        if not conv["messages"] and key not in self.live:
            self.chat.show_widget(self._hero(key, conv))
            return
        self.chat.clear()
        for m in conv["messages"][-MAX_RENDERED:]:
            self.chat.add(self._make_row(key, conv, m), animate=False)
        live = self.live.get(key)
        if live:
            self.live_row = self.chat.add(self._make_row(key, conv, {"role": "assistant", **live}, live["text"]), animate=False)

    def _append(self, key: str, msg: dict) -> None:
        conv = self._conv(key)
        if conv is None:
            return
        msg.setdefault("ts", time.time())
        conv["messages"].append(msg)
        self._save_timer.start()
        if key == self.current_key and self.pages.currentWidget() is self.chat_page:
            self.chat.add(self._make_row(key, conv, msg))

    def _prefill_jarvis(self, text: str) -> None:
        self.select(JARVIS_KEY)
        self.composer.setPlainText(text)
        cursor = self.composer.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        self.composer.setTextCursor(cursor)
        self.composer.setFocus()

    def _show_hint(self, text: str, ms: int = 6000) -> None:
        self.hint_lbl.setText(text)
        self.hint_lbl.show()
        QTimer.singleShot(ms, self.hint_lbl.hide)

    # ------------------------------------------------------------------ attachments
    def _attach_menu(self) -> None:
        menu = QMenu(self)
        if self.current_key != JARVIS_KEY:
            menu.addAction(glyph_icon(G["screen"]), "Screenshot of my screen", self._attach_screenshot)
            menu.addAction(glyph_icon(G["attach"]), "Photo or file\u2026", lambda: self._attach_file(images=True))
        else:
            menu.addAction(glyph_icon(G["attach"]), "File\u2026", lambda: self._attach_file(images=False))
            menu.addAction(glyph_icon(G["screen"]), "Ask about my screen",
                           lambda: self._prefill_jarvis("Look at my screen and "))
        menu.addSeparator()
        deep = menu.addAction(glyph_icon(G["globe"]), "Deep research", self._toggle_deep)
        deep.setCheckable(True)
        deep.setChecked(self.current_key in self.deep)
        pos = self.btn_plus.mapToGlobal(self.btn_plus.rect().topLeft())
        pos.setY(pos.y() - menu.sizeHint().height() - 6)
        menu.exec(pos)

    def _attach_screenshot(self) -> None:
        if not any(a["kind"] == "screen" for a in self.attachments):
            self.attachments.append({"kind": "screen", "name": "Screenshot"})
        self._fill_chips()

    def _attach_file(self, images: bool) -> None:
        patterns = "Text files (*.txt *.md *.py *.json *.csv *.log *.js *.ts *.html *.css *.yaml *.yml *.ini)"
        if images:
            patterns = "Images and text (*.png *.jpg *.jpeg *.webp *.bmp *.gif *.txt *.md *.py *.json *.csv *.log *.js *.ts *.html *.css *.yaml *.yml *.ini)"
        paths, _ = QFileDialog.getOpenFileNames(self, "Attach", str(Path.home()), patterns)
        for p in map(Path, paths):
            suffix = p.suffix.lower()
            if suffix in IMAGE_SUFFIXES and images:
                data = image_file_b64(p)
                if data:
                    self.attachments.append({"kind": "image", "name": p.name, "data": data})
            elif suffix in TEXT_SUFFIXES:
                try:
                    text = p.read_text(encoding="utf-8", errors="replace")[:20000]
                except OSError:
                    continue
                self.attachments.append({"kind": "text", "name": p.name, "data": text})
        self._fill_chips()

    def _toggle_deep(self) -> None:
        self.deep ^= {self.current_key}
        self._fill_chips()
        self.composer.setFocus()

    def _fill_chips(self) -> None:
        clear_layout(self.chips_row)
        if self.current_key in self.deep:
            chip = QFrame()
            chip.setObjectName("chip")
            chip.setToolTip("Takes its time: reads your files, searches the web several times, then writes a full report.")
            h = QHBoxLayout(chip)
            h.setContentsMargins(10, 4, 4, 4)
            h.setSpacing(6)
            g = label(G["globe"], "glyph")
            g.setStyleSheet("font-size: 9pt; color: #459FFE;")
            h.addWidget(g)
            h.addWidget(label("Deep research"))
            x = icon_button("close", "Turn off deep research", 22)
            x.setStyleSheet("font-size: 7pt;")
            x.clicked.connect(self._toggle_deep)
            h.addWidget(x)
            self.chips_row.addWidget(chip)
        for a in self.attachments:
            chip = QFrame()
            chip.setObjectName("chip")
            h = QHBoxLayout(chip)
            h.setContentsMargins(10, 4, 4, 4)
            h.setSpacing(6)
            g = label(G["screen"] if a["kind"] == "screen" else G["attach"], "glyph")
            g.setStyleSheet("font-size: 9pt;")
            h.addWidget(g)
            h.addWidget(label(a["name"][:28]))
            x = icon_button("close", f"Remove {a['name']}", 22)
            x.setStyleSheet("font-size: 7pt;")
            x.clicked.connect(lambda _c=False, item=a: self._remove_attachment(item))
            h.addWidget(x)
            self.chips_row.addWidget(chip)
        if self.attachments or self.current_key in self.deep:
            self.chips_row.addStretch(1)
        self._update_send_button()

    def _remove_attachment(self, item: dict) -> None:
        self.attachments = [a for a in self.attachments if a is not item]
        self._fill_chips()

    # ------------------------------------------------------------------ command palette
    def open_palette(self) -> None:
        entries: list[tuple[QIcon, str, object]] = [(glyph_icon(G["compose"]), "New chat", self._new_chat)]
        for b in self.bots:
            entries.append((QIcon(mascot_pixmap(ident(b), b["color"], 20)), b["name"],
                            lambda k=f"bot:{b['id']}": self.select(k)))
        for g in self.groups:
            entries.append((glyph_icon(G["people"]), g["name"], lambda k=f"group:{g['id']}": self.select(k)))
        voice_on = self._voice_active()
        entries += [
            (glyph_icon(G["voice"]), "End voice chat" if voice_on else "Start voice chat",
             lambda: (self.select(JARVIS_KEY), self._set_voice_chat(not voice_on))),
            (glyph_icon(G["routines"]), "Routines", lambda: self.show_page("routines")),
            (glyph_icon(G["screen"]), "Computer", lambda: self.show_page("computer")),
            (glyph_icon(G["study"]), "Study", lambda: self.show_page("study")),
            (glyph_icon(G["robot"]), "Tools & MCP", lambda: self.show_page("tools")),
            (glyph_icon(G["pages"]), "Pages", lambda: self.show_page("pages")),
            (glyph_icon(G["add"]), "New agent", self._create_agent),
            (glyph_icon(G["people"]), "New group chat", self._create_group),
            (glyph_icon(G["mic"]), f"Talk to {self._conv(JARVIS_KEY)['name']}",
             lambda: self.jarvis and self.jarvis.push_to_talk()),
            (glyph_icon(G["stop"]), "Stop everything", lambda: self.jarvis and self.jarvis.stop()),
            (glyph_icon(G["mic"]), f"Turn microphone {'off' if settings.mic_enabled else 'on'}",
             lambda: settings.set("mic_enabled", not settings.mic_enabled)),
            (glyph_icon(G["screen"]), f"Turn screen awareness {'off' if settings.screen_enabled else 'on'}",
             lambda: settings.set("screen_enabled", not settings.screen_enabled)),
            (glyph_icon(G["info"]), "Show or hide details", self._toggle_inspector),
        ]
        CommandPalette(self, entries).open_over(self)

    # ------------------------------------------------------------------ sending
    def _is_busy(self) -> bool:
        if self.current_key in self.busy:
            return True
        return self.current_key == JARVIS_KEY and self.jarvis is not None and self.jarvis_status not in IDLE_STATES

    def _update_send_button(self) -> None:
        has_text = bool(self.composer.toPlainText().strip()) or bool(self.attachments)
        is_jarvis = self.current_key == JARVIS_KEY
        fill = bubble_color(self._conv(self.current_key)["color"]) if not self.current_key.startswith("group:") else "#F5F5F5"
        if is_jarvis and not has_text:
            voice_on = self._voice_active()
            self.btn_primary.set_kind("voice", fill)
            self.btn_primary.set_live(voice_on)
            self.btn_primary.setToolTip("End voice chat" if voice_on else "Start voice chat")
            self.btn_primary.setEnabled(True)
        else:
            self.btn_primary.set_kind("send", fill)
            self.btn_primary.set_live(False)
            self.btn_primary.setToolTip("Send")
            self.btn_primary.setEnabled(has_text and self.current_key not in self.busy)
        self.btn_stop.setVisible(self._is_busy())

    def _primary_clicked(self) -> None:
        if self.btn_primary.kind == "voice":
            self._set_voice_chat(not self._voice_active())
        else:
            self._send()

    def _stop_current(self) -> None:
        if self.current_key in self.busy:
            self.cancel.add(self.current_key)
        elif self.current_key == JARVIS_KEY:
            self.jarvis and self.jarvis.stop()

    def _toggle_think(self, on: bool) -> None:
        key = self.current_key
        if on:
            self.deep.add(key)
        else:
            self.deep.discard(key)
        self._update_think_button()

    def _update_think_button(self) -> None:
        if hasattr(self, "btn_think"):
            on = self.current_key in self.deep
            self.btn_think.blockSignals(True)
            self.btn_think.setChecked(on)
            self.btn_think.blockSignals(False)

    def _send(self) -> None:
        text = self.composer.toPlainText().strip()
        key = self.current_key
        if not text and not self.attachments:
            return
        if key in self.busy:
            return
        files = [a for a in self.attachments if a["kind"] == "text"]
        if files:
            text = (text + "\n\n" if text else "") + "\n\n".join(f"{a['name']}:\n```\n{a['data']}\n```" for a in files)
        deep = key in self.deep
        if key == JARVIS_KEY and not deep:
            if self.jarvis is None:
                self._show_hint(f"{self._conv(key)['name']} isn't running. Open Buddy from its shortcut.")
                return
            pictures = [a["data"] for a in self.attachments if a["kind"] == "image"]
            if any(a["kind"] == "screen" for a in self.attachments):
                shot = capture_screen_b64()
                if shot:
                    pictures.append(shot)
            if pictures:
                import phone_share

                phone_share.add_pending_images(pictures)
                text = text or "What is in this picture?"
            self.composer.clear()
            self.attachments = []
            self._fill_chips()
            self.jarvis.send_text(text)  # the runtime echoes it back as a user_text event
            return
        images = [a["data"] for a in self.attachments if a["kind"] == "image"]
        wants_screen = any(a["kind"] == "screen" for a in self.attachments)
        names = [a["name"] for a in self.attachments if a["kind"] != "text"]
        shown = text or "(attachment)"
        if names:
            shown += "\n\n" + " \u00b7 ".join(f"\U0001f4ce {n}" for n in names)
        self.composer.clear()
        self.attachments = []
        self._fill_chips()
        self._append(key, {"role": "user", "content": shown})
        target = self._run_group if key.startswith("group:") else self._run_persona

        def run() -> None:
            imgs = list(images)
            if wants_screen:
                shot = capture_screen_b64()
                if shot:
                    imgs.append(shot)
            target(key, text, imgs, deep)

        threading.Thread(target=run, daemon=True).start()

    def _history(self, conv: dict, group: bool, limit: int = 16) -> list[dict]:
        out = []
        for m in conv["messages"][-limit:]:
            if group and m["role"] != "user":
                out.append({"role": "assistant", "content": f"{m.get('sender', '')}: {m['content']}"})
            else:
                out.append({"role": m["role"], "content": m["content"]})
        return out

    def _stream(self, key: str, bot: dict, system: str, history: list[dict], images: list[str],
                sender_label: str | None = None, deep: bool = False, routine_state: dict | None = None) -> str:
        """Answer one request with the strategy in the active agent profile."""
        import agent_profile

        profile = agent_profile.active()

        def turn(turn_bot: dict, turn_history: list[dict], label: str | None = None) -> str:
            return self._stream_once(key, turn_bot, system, turn_history, images if turn_history is history else [],
                                     label or sender_label, deep, routine_state, profile)

        return agent_profile.run_strategy(profile["strategy"] if bot.get("pc_access", True) and not deep else "single",
                                          bot, history, turn, stopped=lambda: key in self.cancel)

    def _stream_once(self, key: str, bot: dict, system: str, history: list[dict], images: list[str],
                     sender_label: str | None, deep: bool, routine_state: dict | None, profile: dict) -> str:
        """One agent turn: the model may call PC and web tools (many times in deep research) before it answers."""
        sender = sender_label or bot["name"]
        if resource_monitor.monitor.paused:
            msg = "Buddy is paused. Click **Resume** in the sidebar to continue."
            self.stream_started.emit(key, bot["id"], sender)
            self.stream_finished.emit(key, bot["id"], sender, msg)
            return msg
        default_model = bot.get("model") or pc_tools.chat_model()
        last_user = next((m.get("content", "") for m in reversed(history) if m.get("role") == "user"), "")
        use_cloud = cloud_brain.active() and not images
        if use_cloud:
            model, task_label, should_offload = default_model, "", False
        else:
            model, task_label, should_offload = pc_tools.pick_model(last_user, default_model, deep=deep)
            if images:
                seeing = pc_tools.model_that_can_see(model)
                if seeing is None:
                    msg = ("None of your installed models can see images. Install one, such as qwen2.5vl:3b (about 3 GB), "
                           "in Tools & MCP, and I'll use it by myself.")
                    self.stream_started.emit(key, bot["id"], sender)
                    self.stream_finished.emit(key, bot["id"], sender, msg)
                    return msg
                model = seeing
        eff_ctx = pc_tools.effective_ctx()
        res_note = ""
        if not use_cloud and not deep and not should_offload:
            model, eff_ctx, res_note = resource_monitor.monitor.effective_model(model)
        self.stream_started.emit(key, bot["id"], sender)
        capabilities = None
        if not use_cloud:
            try:
                capabilities = pc_tools._ollama("/api/show", {"model": model}).get("capabilities")
            except Exception:
                pass
        if (not use_cloud and bot.get("pc_access", True) and isinstance(capabilities, list)
                and "tools" not in capabilities):
            try:
                available = pc_tools._ollama("/api/tags").get("models", [])
                candidates = sorted((m for m in available if m.get("name") and "embed" not in m["name"].lower()
                                     and not net_policy.is_remote_model(m)),
                                    key=lambda m: int(m.get("size") or float("inf")))
                for candidate in candidates:
                    name = candidate["name"]
                    caps = pc_tools._ollama("/api/show", {"model": name}).get("capabilities")
                    if isinstance(caps, list) and "tools" in caps and (not images or "vision" in caps):
                        model, capabilities = name, caps
                        res_note = f"Using {name} for tool support"
                        break
            except Exception:
                pass
        if images and (not isinstance(capabilities, list) or "vision" not in capabilities):
            msg = ("I can't verify this model supports images." if capabilities is None else
                   "This model can't interpret images. Choose a vision-capable model in Settings.")
            self.stream_finished.emit(key, bot["id"], sender, msg)
            return msg
        if isinstance(capabilities, list) and "tools" not in capabilities and bot.get("pc_access", True):
            from actions_mcp import explicit_action_request
            if explicit_action_request(last_user):
                msg = "This model can chat, but it can't use tools. Choose a tool-capable model in Settings for that task."
                self.stream_finished.emit(key, bot["id"], sender, msg)
                return msg
        steps: list[str] = []
        if res_note:
            steps.append(res_note)
            self.stream_chunk.emit(key, f"*{res_note}\u2026*")
        if should_offload:
            steps.append(f"Loading {model} ({task_label})")
            self.stream_chunk.emit(key, f"*{steps[-1]}\u2026*")
            pc_tools.make_room_for_research(model)
        import hw_setup
        weak_pc = hw_setup.is_weak_pc()
        use_tools = bot.get("pc_access", True) and (not isinstance(capabilities, list) or "tools" in capabilities)
        parts = [system.strip()]
        if use_tools:
            parts.append(pc_tools.TOOLS_PROMPT.format(home=Path.home(), workspace=pc_tools.DEFAULT_WORK_DIR))
            if self.jarvis is not None:
                parts.append("Use computer_task only if the user asks you to control their computer or the task actually requires visible desktop interaction. Prefer your ordinary tools when they can do the job. This operates the user's shared PC, not a separate computer, and runs in the background; do not claim it finished before its result is reported.")
            if weak_pc:
                parts.append(pc_tools.WEAK_PC_CONTROL_PROMPT)
            if deep:
                parts.append(pc_tools.DEEP_RESEARCH_PROMPT)
        from brain import wants_detail
        detail = wants_detail(last_user, settings.reply_style)
        parts.append("Answer completely with runnable code and explanation when requested. Avoid filler." if detail else "Keep everyday replies concise. Use Markdown when it helps.")
        msgs = [{"role": "system", "content": "\n\n".join(p for p in parts if p)}]
        for i, m in enumerate(history):
            entry = dict(m)
            if images and i == len(history) - 1 and m["role"] == "user":
                entry["images"] = images
            msgs.append(entry)
        long_task = use_tools and not deep and pc_tools.is_long_task(last_user)
        budget = 40 if deep else pc_tools.LONG_TASK_ROUNDS if long_task else profile["max_rounds"]
        reminders, still_missing, prompt_tokens, reply_errors, length_reminders = 0, None, 0, 0, 0
        allowed = bot.get("tools")         # a bot can be limited to some tools; None means all
        tools = [t for t in pc_tools.tools_for(last_user, "lean" if eff_ctx < 4096 else profile["tools"])
                 if allowed is None or t["function"]["name"] in allowed]

        def shown(answer: str) -> str:
            if not steps:
                return answer
            trail = steps[-4:] if answer else steps[-6:]
            head = "\n".join(f"*{s}\u2026*" for s in trail)
            return f"{head}\n\n{answer}" if answer else head

        full, nudges = "", 0
        tool_nudge = use_tools and bool(tools) and pc_tools.names_existing_path(last_user)
        recovering = False
        attempted_actions = set()
        outcomes: dict[tuple, int] = {}
        approve_all = False
        try:
            for round_no in range(budget + 2):
                if not use_cloud:
                    pc_tools.enforce_vram_budget(model)
                if prompt_tokens > 0.6 * eff_ctx and pc_tools.trim_old_results(msgs):
                    prompt_tokens = 0
                body = {"model": model, "messages": msgs, "stream": True,
                        "options": {"num_ctx": eff_ctx}}
                if profile["think"] == "off" and not use_cloud and not deep and "thinking" in (capabilities or []):
                    body["think"] = False
                elif (profile["think"] == "low" or fit.tested(model).get("think") == "low") and not use_cloud and not deep and model.lower().startswith("gpt-oss"):
                    body["think"] = "low"        # the only family here with levels; others think or don't
                if profile["temperature"] is not None:
                    body["options"]["temperature"] = profile["temperature"]
                if detail:
                    body["options"]["num_predict"] = 4096 if use_cloud else -1
                else:
                    # Small models sometimes never stop. Thinking counts too, so models that think get more room.
                    body["options"]["num_predict"] = 8192 if long_task else 4096 if use_cloud or "thinking" in (capabilities or []) else 2048
                if deep or should_offload:
                    body["keep_alive"] = "10m"
                if recovering and not use_cloud and model.lower().startswith("gpt-oss"):
                    body["think"] = "low"
                    if not detail:
                        body["options"]["num_predict"] = 1024
                if use_tools and round_no < budget and not recovering:
                    body["tools"] = tools
                    if self.jarvis is not None and allowed is None:
                        body["tools"] = list(body["tools"]) + [pc_tools._fn(
                            "computer_task", "Start a visible desktop task using Buddy's shared computer operator. The task runs in the background.",
                            {"goal": {"type": "string"}}, ["goal"])]
                text, thinking, calls, last, done_reason = "", "", [], 0.0, ""
                try:
                    for chunk in cloud_brain.chat_stream(body, use_cloud):
                        if key in self.cancel:
                            break
                        if "fallback" in chunk:
                            use_cloud = False
                            steps.append(f"{chunk['fallback']} Answering on this PC")
                            self.stream_chunk.emit(key, shown(""))
                            continue
                        msg = chunk.get("message") or {}
                        done_reason = chunk.get("done_reason") or done_reason
                        prompt_tokens = (chunk.get("prompt_eval_count") or 0) + (chunk.get("eval_count") or 0) or prompt_tokens
                        calls += msg.get("tool_calls") or []
                        text += msg.get("content") or ""
                        thinking += msg.get("thinking") or ""
                        now = time.monotonic()
                        if text and now - last > 0.04:
                            self.stream_chunk.emit(key, shown(text))
                            last = now
                except cloud_brain.ReplyError as e:
                    # A reply Ollama can't read, often a broken tool call, should not end the job.
                    reply_errors += 1
                    if reply_errors > 3 or key in self.cancel:
                        raise
                    logging.getLogger("jarvis.workspace").warning("unreadable reply from %s, trying again: %s", model, e)
                    msgs.append({"role": "user", "content": (
                        "Your last reply could not be read, so nothing from it happened. Continue with one small step: "
                        "a single tool call with complete, valid arguments.")})
                    continue
                if text and not calls and body.get("tools") and not use_cloud:
                    calls = pc_tools.calls_in_text(text, {t["function"]["name"] for t in body["tools"]})
                    text = "" if calls else text
                full = text
                if long_task and not calls and not recovering and key not in self.cancel and round_no < budget - 1:
                    # Do not take "finished" at its word while files the user asked for are missing.
                    missing = pc_tools.missing_files(last_user)
                    short = [] if missing else pc_tools.short_files(last_user)
                    progress = (missing, short, len(steps))
                    reminders = reminders + 1 if progress == still_missing else 0
                    still_missing = progress
                    if short and length_reminders < 3:
                        length_reminders += 1
                        msgs.append({"role": "assistant", "content": text or "I'm continuing."})
                        msgs.append({"role": "user", "content": (
                            f"Almost finished, but {'; '.join(short)}. Read it, add the missing detail from the real data, not filler, "
                            "and save the complete file again.")})
                        self.stream_chunk.emit(key, shown(""))
                        continue
                    if missing and reminders < 4:
                        msgs.append({"role": "assistant", "content": text or "I'm continuing."})
                        msgs.append({"role": "user", "content": (
                            f"Not finished. These files from my request don't exist yet: {', '.join(missing[:12])}. "
                            + ("Don't describe what you will do. " if reminders else "") +
                            f"Create {missing[0]} now with your tools, then continue with the rest.")})
                        self.stream_chunk.emit(key, shown(""))
                        continue
                if text.strip() and not calls and done_reason == "length":
                    full = text + "\n\n*Stopped at the length limit. Say \u201ccontinue\u201d for more.*"
                    break
                if key in self.cancel or recovering:
                    break
                if tool_nudge and not calls and round_no == 0:
                    # Small models often claim they can't open files while holding the tools to do it.
                    tool_nudge = False
                    msgs.append({"role": "assistant", "content": text})
                    msgs.append({"role": "user", "content": pc_tools.TOOL_NUDGE})
                    self.stream_chunk.emit(key, shown(""))
                    continue
                if (not calls and not text.strip()) or round_no >= budget:
                    recovering = True
                    msgs.append({"role": "user", "content": (
                        "Give a brief final answer in the visible reply. Use only the available evidence. "
                        "Do not call tools or claim actions whose results were not verified."
                    )})
                    continue
                if not calls and deep and use_tools and round_no < budget - 1 and key not in self.cancel:
                    pages = sum(s.startswith("Reading ") and "." in s for s in steps)
                    searches = sum(s.startswith("Searching the web") for s in steps)
                    if (len(steps) < 10 or searches < 3 or pages < 3) and nudges < 3:
                        nudges += 1
                        msgs.append({"role": "assistant", "content": text})
                        msgs.append({"role": "user", "content": pc_tools.DEEP_RESEARCH_NUDGE.format(
                            steps=len(steps), searches=searches, pages=pages)})
                        self.stream_chunk.emit(key, shown(""))
                        continue
                if not calls or key in self.cancel:
                    break
                assistant = {"role": "assistant", "content": text, "tool_calls": calls}
                if thinking and not use_cloud:
                    assistant["thinking"] = thinking
                msgs.append(assistant)
                for call in calls:
                    if key in self.cancel:
                        break
                    fn = call.get("function") or {}
                    name, args = fn.get("name", ""), fn.get("arguments") or {}
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except ValueError:
                            args = {}
                    if not isinstance(args, dict):
                        args = {}
                    steps.append(pc_tools.describe(name, args))
                    self.stream_chunk.emit(key, shown(""))
                    operation = (name, json.dumps(args, sort_keys=True))
                    needs_ok = pc_tools.needs_approval(name, args, last_user)
                    if allowed is not None and name not in allowed:
                        result = f"{name} is not available to this agent."
                    elif needs_ok and operation in attempted_actions:
                        result = "Repeated action withheld. Verify the earlier result before trying again."
                    else:
                        if needs_ok:
                            # A different action changes the situation, so an earlier one may be worth repeating.
                            attempted_actions = {operation}
                        def approve_action(action):
                            nonlocal approve_all
                            if key in self.cancel:
                                return False
                            from safety_gate import requests_installation
                            if approve_all and not requests_installation(name, args) and not pc_tools.deletes_folder(name, args):
                                return True
                            decision = self._approved(bot.get("name", "Buddy"), action, key)
                            approve_all = decision == "all"
                            return decision in {"once", "all"} and key not in self.cancel

                        if name == "computer_task":
                            goal = str(args.get("goal") or "").strip()
                            if not goal:
                                result = "No computer task was provided."
                            elif not approve_action(f"Use the shared desktop for: {goal}"):
                                result = "Computer task was not approved."
                            elif self.jarvis is None:
                                result = "The computer operator is not running."
                            else:
                                future = asyncio.run_coroutine_threadsafe(
                                    self.jarvis.actions.computer_task({"goal": goal, "mode": "desktop"}), self.jarvis.loop)
                                result = future.result(timeout=15)
                                if routine_state is not None and "started in the background" in result:
                                    routine_state["desktop_pending"] = True
                        else:
                            result = pc_tools.run(name, args, approve=approve_action, user_text=last_user, turn_id=key)
                    # The same step with the same outcome for the third time is a loop, even when other steps come in between.
                    outcome = (*operation, str(result).removeprefix("[Cached receipt: already completed] "))
                    outcomes[outcome] = outcomes.get(outcome, 0) + 1
                    if outcomes[outcome] >= 3:
                        missing = pc_tools.missing_files(last_user) if long_task else []
                        todo = f"Create {missing[0]} now." if missing else "Finish the request with what you have."
                        result = (f"{str(result)[:300]}\n\nYou have now done exactly this {outcomes[outcome]} times with the same result. "
                                  f"Do not repeat it. {todo}")
                    msgs.append({"role": "tool", "tool_name": name, "content": result})
        except Exception as e:
            if routine_state is not None:
                routine_state["failed"] = True
            full = (full + "\n\n" if full else "") + f"\u26a0 {model}: {e}"
        finally:
            if should_offload:
                pc_tools.unload(model)
        answer = full.strip() or ("Stopped." if key in self.cancel else "The model returned no final answer. Any tool steps shown above should be checked before retrying.")
        if steps:
            answer += f"\n\n*Activity entries: {len(steps)}.*"
        self.stream_finished.emit(key, bot["id"], sender, answer)
        return full.strip() or answer

    def _approved(self, bot_name: str, action: str, key: str) -> str:
        """Wait for a UI decision, but stop waiting when this task is cancelled."""
        req = {"text": action, "bot": bot_name, "event": threading.Event(), "decision": "deny", "key": key}
        self.approval_requested.emit(req)
        while not req["event"].wait(0.2):
            if key in self.cancel:
                return "deny"
        return req["decision"]

    def _ask_approval(self, req: dict) -> None:
        if req["key"] in self.cancel:
            req["event"].set()
            return
        box = QMessageBox(self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setWindowTitle("Buddy needs your approval")
        box.setText(f"{req['bot']} is ready to continue.")
        box.setInformativeText("Approve all applies only to this task, including commands and connected tools. Deleting a whole folder always asks. Open Details to review the requested action.")
        box.setDetailedText(req["text"])
        once = box.addButton("Approve once", QMessageBox.ButtonRole.AcceptRole)
        all_actions = box.addButton("Approve all for this task", QMessageBox.ButtonRole.YesRole)
        deny = box.addButton("Deny", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(deny)
        box.exec()
        req["decision"] = "all" if box.clickedButton() is all_actions else "once" if box.clickedButton() is once else "deny"
        req["event"].set()

    def _run_persona(self, key: str, text: str, images: list[str], deep: bool = False) -> None:
        self.busy_changed.emit(key, True)
        try:
            bot = self._conv(key)
            quick = None if images or deep or not bot.get("pc_access", True) else instant.try_run(text)
            if quick:
                sender = bot["name"]
                self.stream_started.emit(key, bot["id"], sender)
                self.stream_finished.emit(key, bot["id"], sender, quick)
                return
            self._stream(key, bot, bot.get("instructions", ""), self._history(bot, group=False), images, deep=deep)
        finally:
            self.busy_changed.emit(key, False)

    def _run_group(self, key: str, text: str, images: list[str], deep: bool = False) -> None:
        self.busy_changed.emit(key, True)
        try:
            group = self._conv(key)
            members = self._group_members(group)
            if not members:
                self.stream_finished.emit(key, "", "Buddy", "Add members to this group in its details panel.")
                return
            low = text.lower()
            named = [b for b in members if f"@{b['name'].lower()}" in low or f"@{b['name'].split()[0].lower()}" in low]
            targets = named or members
            team = ", ".join(b["name"] for b in members)

            def ask(bot: dict, role: str, sender_label: str | None = None, imgs: list[str] | None = None) -> None:
                system = f"{bot.get('instructions', '')}\nYou are {bot['name']} in a group chat with {team}. {role}"
                self._stream(key, bot, system, self._history(group, group=True), imgs or [], sender_label, deep)

            if group.get("coordinator", True) and len(targets) > 1 and not named:
                lead, others = targets[0], targets[1:]
                ask(lead, f"Split the user's request into a short task for each of: {', '.join(b['name'] for b in others)}.",
                    f"{lead['name']} \u00b7 plan", images)
                for bot in others:
                    if key in self.cancel:
                        return
                    ask(bot, "Do your part of the plan concisely, building on what the others said.")
                if key not in self.cancel:
                    ask(lead, "Combine the team's answers into one clear final answer for the user.",
                        f"{lead['name']} \u00b7 summary")
            else:
                for i, bot in enumerate(targets):
                    if key in self.cancel:
                        return
                    ask(bot, "Reply directly and concisely.", imgs=images if i == 0 else None)
        finally:
            self.busy_changed.emit(key, False)

    # ------------------------------------------------------------------ stream + runtime events
    def _on_stream_started(self, key: str, bot_id: str, sender: str) -> None:
        self.live[key] = {"bot_id": bot_id, "sender": sender, "text": ""}
        bot = self._bot(bot_id)
        if bot:
            WORKING.add(ident(bot))
        if key == self.current_key and self.pages.currentWidget() is self.chat_page:
            conv = self._conv(key)
            self.live_row = self.chat.add(self._make_row(key, conv, {"role": "assistant", **self.live[key]}, ""))

    def _on_stream_chunk(self, key: str, text: str) -> None:
        if key in self.live:
            self.live[key]["text"] = text
        if key == self.current_key and self.live_row is not None:
            follow = self.chat.near_bottom()
            self.live_row.set_text(text)
            if follow:
                QTimer.singleShot(0, self.chat.scroll_to_bottom)

    def _on_stream_finished(self, key: str, bot_id: str, sender: str, text: str) -> None:
        self.live.pop(key, None)
        bot = self._bot(bot_id)
        if bot and (bot["id"] != JARVIS_ID or self.jarvis_status in IDLE_STATES):
            WORKING.discard(ident(bot))
        conv = self._conv(key)
        if conv is not None:
            msg = {"role": "assistant", "bot_id": bot_id, "sender": sender, "content": text, "ts": time.time()}
            conv["messages"].append(msg)
            self._save_timer.start()
            if key == self.current_key and self.pages.currentWidget() is self.chat_page and self.live_row is None:
                self.chat.add(self._make_row(key, conv, msg))
        if key == self.current_key and self.live_row is not None:
            self.live_row.set_text(text)
            self.live_row = None
            if self.chat.near_bottom():
                QTimer.singleShot(0, self.chat.scroll_to_bottom)
            # Rebuild the completed row with its history actions.
            QTimer.singleShot(0, self._render)

    def _on_busy_changed(self, key: str, busy: bool) -> None:
        if busy:
            self.busy.add(key)
        else:
            self.busy.discard(key)
            self.cancel.discard(key)
        if key == self.current_key:
            self._update_header()
        self._update_send_button()

    def _on_jarvis_event(self, name: str, payload) -> None:
        jarvis = self._conv(JARVIS_KEY)
        if name == "first_model":
            self._first_model_chosen(payload)
            return
        if name == "user_text":
            shown = (
                "(you waved at the camera)" if payload.startswith("[Gesture]")
                else "(you're back at the desk)" if payload.startswith("[Presence]")
                else payload[7:] if payload.startswith("[Task] ") else payload
            )
            self._append(JARVIS_KEY, {"role": "user", "content": shown})
        elif name == "reply_delta":
            if JARVIS_KEY not in self.live:
                self._on_stream_started(JARVIS_KEY, JARVIS_ID, jarvis["name"])
            self._on_stream_chunk(JARVIS_KEY, self.live[JARVIS_KEY]["text"] + str(payload))
        elif name == "reply_reset":
            if JARVIS_KEY in self.live:
                self._on_stream_chunk(JARVIS_KEY, "")
        elif name == "reply_done":
            text = payload if isinstance(payload, str) and payload.strip() else (self.live.get(JARVIS_KEY) or {}).get("text", "")
            if text.strip():
                if JARVIS_KEY not in self.live:
                    self._on_stream_started(JARVIS_KEY, JARVIS_ID, jarvis["name"])
                self._on_stream_finished(JARVIS_KEY, JARVIS_ID, jarvis["name"], text.strip())
            elif JARVIS_KEY in self.live:
                self.live.pop(JARVIS_KEY, None)
                if self.current_key == JARVIS_KEY:
                    self._render()
        elif name == "status":
            self.jarvis_status = payload.get("status", Status.IDLE) if isinstance(payload, dict) else Status.IDLE
            if self.jarvis_status in IDLE_STATES:
                WORKING.discard(ident(jarvis))
            else:
                WORKING.add(ident(jarvis))
            self._refresh_footer()
            if self.current_key == JARVIS_KEY:
                self._update_header()
                self._update_send_button()
                self._sync_voice_chat()
        elif name == "jobs":
            self.jobs = list(payload or [])
            self._fill_jobs()
        elif name == "routines":
            self.routines = list(payload or [])
            if self.pages.currentWidget() is self.routines_page:
                self._fill_routines()
        elif name == "settings":
            self._sync_voice_chat()
            self._update_send_button()
            if self.pages.currentWidget() is self.computer_page:
                self._fill_computer()
        elif name == "hint" and payload:
            self._show_hint(str(payload))

    # ------------------------------------------------------------------ editing agents and groups
    def _new_chat(self) -> None:
        if self.pages.currentWidget() is not self.chat_page:
            self.select(self.current_key)
        conv = self._conv(self.current_key)
        if self.current_key == JARVIS_KEY and self.jarvis is not None:
            self.jarvis.brain.reset_conversation()
        conv["messages"] = []
        self._save_all()
        self._render()

    def _create_agent(self) -> None:
        name, ok = QInputDialog.getText(self, "New agent", "Name")
        if not ok or not name.strip():
            return
        bot = {
            "id": f"bot-{int(time.time() * 1000)}", "kind": "persona", "name": name.strip(),
            "color": BOT_PALETTE[len(self.bots) % (len(BOT_PALETTE) - 1)], "model": self.models[0], "messages": [],
            "instructions": f"You are {name.strip()}, a helpful assistant.",
        }
        self.bots.append(bot)
        self._save_all()
        self._fill_sidebar()
        self.select(f"bot:{bot['id']}")
        if not self.inspector.isVisible():
            self._toggle_inspector()

    def _create_group(self) -> None:
        name, ok = QInputDialog.getText(self, "New group chat", "Name")
        if not ok or not name.strip():
            return
        group = {
            "id": f"group-{int(time.time() * 1000)}", "name": name.strip(), "coordinator": True, "messages": [],
            "members": [b["id"] for b in self._personas()],
        }
        self.groups.append(group)
        self._save_all()
        self._fill_sidebar()
        self.select(f"group:{group['id']}")

    def _rename(self, key: str, name: str) -> None:
        conv = self._conv(key)
        if conv is None or not name.strip() or conv["name"] == name.strip():
            return
        conv["name"] = name.strip()
        self._save_all()
        self._fill_sidebar()
        if key == self.current_key:
            self.head_title.setText(conv["name"])
        self._refresh_footer()

    def _restyle_current(self) -> None:
        self._save_all()
        self._fill_sidebar()
        self.select(self.current_key)
        self._build_inspector()

    def _recolor(self, color: str) -> None:
        conv = self._conv(self.current_key)
        if conv is None or self.current_key.startswith("group:"):
            return
        conv["color"] = color
        self._restyle_current()

    def _shuffle_look(self) -> None:
        conv = self._conv(self.current_key)
        if conv is None or self.current_key.startswith("group:"):
            return
        conv["look"] = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
        self._restyle_current()

    def _persona_changed(self, **changes) -> None:
        conv = self._conv(self.current_key)
        if conv is None or conv.get("kind") != "persona":
            return
        conv.update(changes)
        self._update_header()
        self._save_timer.start()

    def _toggle_member(self, bot_id: str, on: bool) -> None:
        group = self._conv(self.current_key)
        if group is None:
            return
        if on and bot_id not in group["members"]:
            group["members"].append(bot_id)
        elif not on and bot_id in group["members"]:
            group["members"].remove(bot_id)
        self._update_header()
        self._save_timer.start()
        self._fill_sidebar()
        clear_layout(self.head_avatar_slot)
        self.head_avatar_slot.addWidget(self._avatar(self.current_key, 46))

    def _group_changed(self, on: bool) -> None:
        group = self._conv(self.current_key)
        if group is not None:
            group["coordinator"] = on
            self._save_timer.start()

    def _delete_current(self) -> None:
        key = self.current_key
        conv = self._conv(key)
        if conv is None or key == JARVIS_KEY:
            return
        if QMessageBox.question(self, "Delete", f"Delete {conv['name']} and its messages?") != QMessageBox.StandardButton.Yes:
            return
        if key.startswith("bot:"):
            self.bots.remove(conv)
            for g in self.groups:
                g["members"] = [m for m in g["members"] if m != conv["id"]]
        else:
            self.groups.remove(conv)
        self._save_all()
        self._fill_sidebar()
        self.select(JARVIS_KEY)

    # ------------------------------------------------------------------ routines, computer, pages
    def _fill_routines(self) -> None:
        clear_layout(self.routines_body)
        items = self.routines
        if not items:
            data = _load_json(ROUTINES_FILE, [])
            items = data.get("routines", []) if isinstance(data, dict) else data
        if not items:
            card, cv = make_card()
            card_row(cv, "No routines yet", sub=f"Ask {self._conv(JARVIS_KEY)['name']} for a daily briefing, a reminder or a regular check.")
            self.routines_body.addWidget(card)
            return
        card, cv = make_card()
        for r in items:
            right = QWidget()
            rh = QHBoxLayout(right)
            rh.setContentsMargins(0, 0, 0, 0)
            rh.setSpacing(8)
            run = icon_button("play", "Run now", 30)
            run.clicked.connect(lambda _c=False, n=r.get("name"): self._routine_cmd("run", n))
            sw = Switch(bool(r.get("enabled", True)))
            sw.toggled.connect(lambda on, n=r.get("name"): self._routine_cmd("resume" if on else "pause", n))
            rh.addWidget(run)
            rh.addWidget(sw)
            bot = self._bot(r.get("bot_id")) if r.get("bot_id") else None
            owner = bot["name"] if bot else ("Missing bot" if r.get("bot_id") else "Buddy's agent team")
            status = f" · Last run: {r['last_status']}" if r.get("last_status") else ""
            card_row(cv, r.get("name", "Routine"), right, sub=f"{r.get('schedule', '')} · {owner}{status}", glyph="routines")
        self.routines_body.addWidget(card)

    def _connect_bot_routines(self) -> None:
        scheduler = getattr(self.jarvis, "routines", None)
        if scheduler is not None:
            scheduler.bot_runner = self._dispatch_bot_routine

    async def _dispatch_bot_routine(self, bot_id: str, name: str, goal: str) -> dict:
        future = concurrent.futures.Future()
        self.bot_routine_requested.emit({"bot_id": bot_id, "name": name, "goal": goal, "future": future})
        return await asyncio.wrap_future(future)

    def _start_bot_routine(self, req: dict) -> None:
        future = req["future"]
        key = f"bot:{req['bot_id']}"
        bot = self._bot(req["bot_id"])
        if bot is None or bot.get("kind") != "persona":
            future.set_result({"status": "failed", "text": "The assigned bot is no longer available."})
            return
        if key in self.busy:
            future.set_result({"status": "failed", "text": "The bot is busy with another conversation."})
            return
        self._on_busy_changed(key, True)
        prompt = f"Scheduled routine: {req['name']}\n\n{req['goal']}"
        self._append(key, {"role": "user", "content": prompt})
        history = self._history(bot, group=False)

        def run() -> None:
            try:
                state = {}
                text = self._stream(key, bot, bot.get("instructions", ""), history, [], routine_state=state)
                status = ("failed" if key in self.cancel or state.get("failed") or text.startswith("⚠") or text.startswith("The model returned no final answer")
                          else "desktop job started" if state.get("desktop_pending") else "completed")
                future.set_result({"status": status, "text": text})
            except Exception as exc:
                future.set_result({"status": "failed", "text": str(exc)})
            finally:
                self.busy_changed.emit(key, False)
        threading.Thread(target=run, daemon=True).start()

    def _new_routine_dialog(self) -> None:
        if self.jarvis is None or not getattr(self.jarvis, "routines", None):
            QMessageBox.information(self, "Routines", "Open Buddy from its shortcut to schedule routines.")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("New routine")
        layout = QVBoxLayout(dlg)
        name = QLineEdit()
        name.setPlaceholderText("Routine name")
        goal = QPlainTextEdit()
        goal.setPlaceholderText("What should the bot do?")
        goal.setMinimumHeight(100)
        schedule = QLineEdit()
        schedule.setPlaceholderText("For example: weekdays at 8:30")
        owner = QComboBox()
        owner.addItem("Buddy's agent team", "")
        for bot in self._personas():
            owner.addItem(bot["name"], bot["id"])
        for title, widget in (("Name", name), ("Task", goal), ("Schedule", schedule), ("Run with", owner)):
            layout.addWidget(QLabel(title))
            layout.addWidget(widget)
        note = QLabel("Bot routines use that bot's model and instructions. Keep Buddy running; desktop actions may need approval.")
        note.setWordWrap(True)
        layout.addWidget(note)
        create = QPushButton("Create routine")
        layout.addWidget(create)
        def submit() -> None:
            from routines import parse_schedule
            n, task, timing = name.text().strip(), goal.toPlainText().strip(), schedule.text().strip()
            if not n or not task or not parse_schedule(timing):
                QMessageBox.information(dlg, "New routine", "Enter a name, task, and schedule such as weekdays at 8:30.")
                return
            scheduler = self.jarvis.routines
            bot_id = owner.currentData() or ""
            def save() -> None:
                message = scheduler.create(n, task, timing, kind="task", bot_id=bot_id)
                bus.emit("hint", message)
            self.jarvis.loop.call_soon_threadsafe(save)
            dlg.accept()
        create.clicked.connect(submit)
        dlg.exec()

    def _routine_cmd(self, action: str, name: str | None) -> None:
        if not name:
            return
        if self.jarvis is None:
            self._show_hint("Open Buddy from its shortcut to run or pause routines.")
            return
        self.jarvis.routine_cmd(action, name)

    def _fill_computer(self) -> None:
        clear_layout(self.computer_body)
        self.preview = QLabel()
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumHeight(340)
        self.preview.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.computer_body.addWidget(self.preview)
        for title, rows in (
            ("Senses", (("screen_enabled", "screen", "Screen awareness"), ("camera_enabled", "screen", "Camera"),
                        ("mic_enabled", "mic", "Microphone"), ("tts_enabled", "chat", "Spoken replies"))),
            ("Agents", (("agents_watch", "robot", "Watch agents work"),
                        ("agent_browser_visible", "globe", "Show the agent browser"))),
        ):
            self.computer_body.addWidget(group_label(title))
            card, cv = make_card()
            for key, glyph, text in rows:
                sw = Switch(bool(getattr(settings, key, False)))
                sw.toggled.connect(lambda on, k=key: settings.set(k, on))
                card_row(cv, text, sw, glyph=glyph)
            self.computer_body.addWidget(card)
        self._refresh_preview()
        self._screen_timer.start()

    def _refresh_preview(self) -> None:
        if self.pages.currentWidget() is not self.computer_page:
            self._screen_timer.stop()
            return
        try:
            import mss

            with mss.mss() as sct:
                shot = sct.grab(sct.monitors[1])
            img = QImage(shot.rgb, shot.width, shot.height, 3 * shot.width, QImage.Format.Format_RGB888).copy()
            dpr = self.devicePixelRatioF()
            pm = QPixmap.fromImage(img).scaled(
                int(self.preview.width() * dpr), int(self.preview.height() * dpr),
                Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation,
            )
            pm.setDevicePixelRatio(dpr)
            self.preview.setPixmap(rounded(pm, 14))
        except Exception as e:
            self.preview.setText(f"Screen capture failed: {e}")

    def _fill_settings(self) -> None:
        import data_portability
        import modes

        clear_layout(self.settings_body)
        self.settings_body.addWidget(group_label("Setup mode & workspace"))
        mcard, mcv = make_card()
        m_btn = QPushButton("Change mode")
        m_btn.clicked.connect(self._open_mode_wizard)
        info = modes.mode_manager.summary()
        card_row(mcv, f"Active mode: {info['label']}", m_btn, glyph="shield",
                 sub="Workspace: " + str(info["workspace"]).replace("\\", "\\\u200b"))      # may wrap after a folder
        net = net_policy.current()
        offline_sw = Switch(net.offline)
        offline_sw.setEnabled(not net.managed)

        def _set_offline(on: bool) -> None:
            changed, msg = net_policy.set_user_offline(on)
            (QMessageBox.information if changed else QMessageBox.warning)(self, "Offline mode", msg)
            QTimer.singleShot(0, self._fill_settings)

        offline_sw.toggled.connect(_set_offline)
        card_row(mcv, "Offline mode", offline_sw, glyph="shield",
                 sub=net.reason if net.offline else
                 "Refuses connections beyond this PC. Also blocks PowerShell, MCP servers and browser agents.")
        self.settings_body.addWidget(mcard)

        self.settings_body.addWidget(group_label("Privacy, legal & data portability (no account needed)"))
        pcard, pcv = make_card()
        exp_btn = QPushButton("Export my data (.zip)")

        def _do_export() -> None:
            dest, _ = QFileDialog.getSaveFileName(self, "Export BuddyAI Data", "buddyai-backup.zip", "Zip Archives (*.zip)")
            if not dest:
                return
            ok, msg, _ = data_portability.export_user_data(Path(dest))
            if ok:
                QMessageBox.information(self, "Export Complete", msg)
            else:
                QMessageBox.warning(self, "Export Blocked", msg)

        exp_btn.clicked.connect(_do_export)
        card_row(pcv, "Move your data to another PC", exp_btn, glyph="folder",
                 sub="Exports chats, memories, routines, settings, and skills with SHA-256 verification.")

        imp_btn = QPushButton("Import data (.zip)")

        def _do_import() -> None:
            src, _ = QFileDialog.getOpenFileName(self, "Import BuddyAI Data", "", "Zip Archives (*.zip)")
            if not src:
                return
            ok, msg, _ = data_portability.import_user_data(Path(src))
            if ok:
                QMessageBox.information(self, "Import Complete", msg)
            else:
                QMessageBox.warning(self, "Import Failed", msg)

        imp_btn.clicked.connect(_do_import)
        card_row(pcv, "Restore data from backup", imp_btn, glyph="folder",
                 sub="Verifies every file hash before restoring locally.")

        pol_btn = QPushButton("View Privacy && Disclaimers")
        pol_btn.clicked.connect(self._open_privacy_dialog)
        card_row(pcv, "Privacy Policy, MIT License & Disclaimers", pol_btn, glyph="info",
                 sub="Zero sign-up, zero telemetry, 100% local ownership.")
        self.settings_body.addWidget(pcard)

        self._voice_settings(self.settings_body)

    def _microphone_row(self, content) -> None:
        import microphones

        listener = getattr(getattr(self.jarvis, "audio", None), "listener", None)
        try:
            mics = microphones.available()
        except Exception:
            logging.getLogger("jarvis.workspace").exception("could not list microphones")
            mics = []
        mic_box = QComboBox()
        mic_box.addItem("Automatic", "")
        for m in mics:
            mic_box.addItem(m["name"] + ("  (Windows default)" if m["default"] else ""), m["name"])
        if settings.microphone and mic_box.findData(settings.microphone) < 0:
            mic_box.addItem(f"{settings.microphone}  (not connected)", settings.microphone)
        mic_box.setCurrentIndex(max(0, mic_box.findData(settings.microphone)))
        mic_box.currentIndexChanged.connect(lambda i: settings.set("microphone", mic_box.itemData(i)) if i >= 0 else None)
        find = QPushButton("Find my mic")
        find.setEnabled(listener is not None and settings.mic_enabled)
        controls = QWidget()
        row = QHBoxLayout(controls)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addWidget(mic_box)
        row.addWidget(find)
        card_row(content, "Microphone", controls, glyph="mic",
                 sub="Automatic uses the Windows default and moves on if it is silent. After plugging in a new one, restart Buddy.")

        class _Found(QObject):
            done = pyqtSignal(str)

        found = _Found(controls)

        def on_found(name: str) -> None:
            find.setText("Find my mic")
            find.setEnabled(True)
            if name:
                mic_box.setCurrentIndex(max(0, mic_box.findData(name)))
            self._show_hint(f"{name} hears you best, so I'm using it." if name else
                            "No microphone heard anything. Check that one is plugged in and not muted.")

        found.done.connect(on_found)

        def search() -> None:
            name = ""
            try:
                name = listener.find_microphone()
            except Exception:
                logging.getLogger("jarvis.workspace").exception("finding a microphone failed")
            try:
                found.done.emit(name)
            except RuntimeError:
                pass                                    # the settings page was closed meanwhile

        def start() -> None:
            find.setText("Keep talking…")
            find.setEnabled(False)
            threading.Thread(target=search, daemon=True).start()

        find.clicked.connect(start)

        level = QProgressBar()
        level.setRange(0, 100)
        level.setTextVisible(False)
        level.setFixedSize(160, 8)
        now = label("", "caption")
        meter = QWidget()
        mrow = QHBoxLayout(meter)
        mrow.setContentsMargins(0, 0, 0, 0)
        mrow.addWidget(now)
        mrow.addWidget(level)
        why = label("", "caption", wrap=True)
        why.setContentsMargins(16, 0, 16, 12)
        card_row(content, "What Buddy hears", meter, sub="Talk normally. The bar should move.")
        content.addWidget(why)

        def tick() -> None:
            on = listener is not None and settings.mic_enabled
            now.setText((listener.mic_name or "Starting…") if on else "Microphone is off")
            level.setValue(min(100, int(600 * listener.level)) if on else 0)
            why.setText(listener.why() if listener is not None else "Open Buddy from its shortcut to use the microphone.")

        timer = QTimer(meter)
        timer.timeout.connect(tick)
        timer.start(120)
        tick()

        forget = QPushButton("Forget my voice")

        def forget_voice() -> None:
            from voiceprint import gate

            gate.reset()
            forget.setText("Forgotten")

        forget.clicked.connect(forget_voice)
        card_row(content, "Learned voice", forget, sub="Buddy learns who says the wake phrase and then ignores others. Reset it if Buddy ignores you.")

    def _voice_settings(self, body=None) -> None:
        if body is None:
            body = self.tools_body
        body.addWidget(group_label("Assistant settings"))
        card, content = make_card()
        phrase = QLineEdit(wake_phrase())
        phrase.setMaxLength(64)
        save = QPushButton("Save wake phrase")

        def save_phrase():
            value = " ".join(phrase.text().split())
            if not re.fullmatch(r"[^\W\d_]+(?:[ '-][^\W\d_]+){0,7}", value, flags=re.UNICODE):
                QMessageBox.information(self, "Wake phrase", "Enter one to eight words, such as Hey Buddy.")
                return
            settings.set("wake_phrase", value)
            settings.set("wake_word_required", True)
            save.setText("Saved")

        save.clicked.connect(save_phrase)
        phrase.returnPressed.connect(save_phrase)
        phrase_controls = QWidget()
        phrase_row = QHBoxLayout(phrase_controls)
        phrase_row.setContentsMargins(0, 0, 0, 0)
        phrase_row.setSpacing(8)
        phrase.setMinimumWidth(180)
        save.setText("Save")
        phrase_row.addWidget(phrase)
        phrase_row.addWidget(save)
        card_row(content, "Wake phrase", phrase_controls, sub="Say this to start a conversation.")
        self._microphone_row(content)
        choices = QComboBox()
        from audio_io import _cloned_voice_installed

        cloned = _cloned_voice_installed()
        for name in VOICE.available() if cloned else ():
            choices.addItem(name.title(), name)
        if not cloned:                                  # these names would do nothing, so do not offer them
            choices.addItem("Standard voice", settings.voice)
            choices.setEnabled(False)
        for index, path in enumerate(sorted((DATA_DIR / "voice_clips").glob("imported-*/reference.wav")) if cloned else (), 1):
            choices.addItem(f"Imported voice {index}", path.parent.name)
        choices.setCurrentIndex(choices.findData(settings.voice))
        choices.currentIndexChanged.connect(lambda index: settings.set("voice", choices.itemData(index)) if index >= 0 else None)
        card_row(content, "Speaking voice", choices, glyph="mic")
        drop = VoiceDropButton()
        drop.setEnabled(not self._voice_importing)
        drop.file_dropped.connect(self._import_voice_clip)
        drop.clicked.connect(self._browse_voice_clip)
        card_row(content, "Import a voice", drop, sub="Use a clear 3–12 second clip with the speaker’s permission. Requires F5-TTS and a supported NVIDIA GPU.")
        body.addWidget(card)

        body.addWidget(group_label("Privacy & shortcuts"))
        card, content = make_card()
        hide_cb = QCheckBox("Hide BuddyAI")
        hide_cb.setChecked(bool(settings.hide_from_capture))
        hide_cb.toggled.connect(lambda checked: settings.set("hide_from_capture", bool(checked)))
        card_row(content, "Screen capture", hide_cb, sub="Hide Buddy from supported screenshots and recordings.")

        sc_enabled_cb = QCheckBox("Enable global keyboard shortcuts")
        sc_enabled_cb.setChecked(bool(settings.shortcuts_enabled))
        sc_enabled_cb.toggled.connect(lambda checked: settings.set("shortcuts_enabled", bool(checked)))
        card_row(content, "Global shortcuts", sc_enabled_cb, sub="Changes take effect after restarting Buddy.")

        import shortcuts as _shortcuts
        sc_edits: dict[str, QLineEdit] = {}
        for action_id, info in _shortcuts.load_shortcuts().items():
            ed = QLineEdit(str(info["combo"]))
            ed.setMaxLength(32)
            sc_edits[action_id] = ed
            ed.setFixedWidth(150)
            card_row(content, str(info["label"]), ed)

        sc_btns = QHBoxLayout()
        sc_save = QPushButton("Save shortcuts")
        sc_reset = QPushButton("Reset shortcuts")

        def _save_shortcuts():
            try:
                _shortcuts.set_shortcuts({aid: ed.text() for aid, ed in sc_edits.items()})
                sc_save.setText("Saved (restart for global)")
            except ValueError as err:
                QMessageBox.warning(self, "Invalid shortcut", str(err))

        def _reset_shortcuts():
            defaults = _shortcuts.reset_defaults()
            for aid, info in defaults.items():
                if aid in sc_edits:
                    sc_edits[aid].setText(str(info["combo"]))
            sc_save.setText("Save shortcuts")

        sc_save.clicked.connect(_save_shortcuts)
        sc_reset.clicked.connect(_reset_shortcuts)
        sc_btns.addWidget(sc_save)
        sc_btns.addWidget(sc_reset)
        buttons = QWidget()
        button_row = QHBoxLayout(buttons)
        button_row.setContentsMargins(16, 12, 16, 16)
        button_row.addStretch()
        button_row.addLayout(sc_btns)
        content.addWidget(buttons)
        body.addWidget(card)
        body.addWidget(group_label("Module preferences"))
        card, content = make_card()
        content.setContentsMargins(16, 16, 16, 16)
        content.setSpacing(4)

        import features as _features
        content.addWidget(label("Saved for setup. Re-run the installer to add dependencies. These preferences do not disable running features.", "caption", wrap=True))
        feat_state = _features.load_features()
        for fkey, finfo in _features.FEATURE_CATALOG.items():
            fcb = QCheckBox(str(finfo["label"]))
            fcb.setChecked(bool(feat_state.get(fkey, False)))
            fcb.toggled.connect(lambda checked, k=fkey: _features.set_feature(k, bool(checked)))
            content.addWidget(fcb)
        body.addWidget(card)
        body.addWidget(group_label("Appearance & replies"))
        card, content = make_card()
        app_colors = QComboBox()
        for label_text, key in (("Olive & Gold", "olive"), ("Aegean & Lilac", "aegean"),
                                ("Terracotta & Mint", "terracotta"), ("White & Ink", "white"),
                                ("Black & Chalk", "black")):
            app_colors.addItem(label_text, key)
        app_colors.setCurrentIndex(max(0, app_colors.findData(settings.app_palette)))

        def set_app_palette():
            name = app_colors.currentData()
            settings.set("app_palette", name)
            self._apply_app_palette(name)

        app_colors.currentIndexChanged.connect(set_app_palette)
        card_row(content, "App colors", app_colors, sub="Choose the same palette used on the Buddy website.")
        reply = QComboBox()
        reply.addItem("Balanced · brief by default, detailed when needed", "balanced")
        reply.addItem("Detailed · more explanation by default", "detailed")
        reply.setCurrentIndex(max(0, reply.findData(settings.reply_style)))
        reply.currentIndexChanged.connect(lambda _: settings.set("reply_style", reply.currentData()))
        card_row(content, "Reply length", reply, glyph="pages")
        from mascot import COLOR_MIXES
        buddy = self._conv(JARVIS_KEY)
        creature = Mascot(ident(buddy), buddy["color"], 62)
        palette = QComboBox()
        palette.addItem("Current mix", "")
        for name, primary, secondary, outline in COLOR_MIXES:
            spec = f"{primary}|{secondary}|{outline}"
            palette.addItem(QIcon(mascot_pixmap(ident(buddy), spec, 23)), name, spec)
            if buddy["color"].lower() in (name.lower(), spec.lower()):
                palette.setCurrentIndex(palette.count() - 1)

        def change_mix(_: int) -> None:
            spec = palette.currentData()
            if spec:
                buddy["color"] = spec
                creature.set_identity(ident(buddy), spec)
                self._save_all()
                self._fill_sidebar()

        palette.currentIndexChanged.connect(change_mix)
        card_row(content, "Buddy’s color mix", palette, lead=creature)
        body.addWidget(card)

    def _browse_voice_clip(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Choose an audio clip", str(Path.home()), "Audio (*.wav *.mp3 *.m4a *.flac *.ogg *.opus *.aac *.wma *.mp4 *.webm);;All files (*)")
        if path:
            self._import_voice_clip(path)

    def _import_voice_clip(self, path: str) -> None:
        if self._voice_importing:
            return
        import hw_setup
        if VOICE.engine != "f5" or not hw_setup.gpu_voice_ok():
            QMessageBox.information(self, "Voice cloning", "Voice cloning needs F5-TTS and a supported NVIDIA GPU. Your current voice remains available.")
            return
        listener = getattr(getattr(self.jarvis, "audio", None), "listener", None)
        if not listener or not listener.ready.is_set():
            QMessageBox.information(self, "Voice cloning", "Speech recognition is still starting. Try again when Buddy is ready.")
            return
        answer = QMessageBox.question(self, "Import voice", "Do you have this speaker’s permission to clone their voice?", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        if not getattr(self, "_voice_import_signal_connected", False):
            self.voice_import_finished.connect(self._voice_import_done)
            self._voice_import_signal_connected = True
        self._voice_importing = True
        if self.pages.currentWidget() is self.settings_page:
            self._fill_settings()
        else:
            self._fill_tools()

        def prepare():
            from voice_import import import_voice
            try:
                def transcribe(audio):
                    segments, _ = listener.stt.transcribe(audio, language=AUDIO.stt_language, vad_filter=True)
                    return " ".join(segment.text.strip() for segment in segments)
                name = import_voice(path, transcribe)
                self.voice_import_finished.emit(name, "")
            except Exception as exc:
                self.voice_import_finished.emit("", str(exc))

        threading.Thread(target=prepare, daemon=True, name="voice-import").start()

    def _voice_import_done(self, name: str, error: str) -> None:
        self._voice_importing = False
        if name:
            settings.set("voice", name)
        if self.pages.currentWidget() is self.tools_page:
            self._fill_tools()
        elif self.pages.currentWidget() is self.settings_page:
            self._fill_settings()
        if error:
            QMessageBox.warning(self, "Voice import failed", error)

    def _phone_connect_card(self) -> None:
        import phone_chat

        self.tools_body.addWidget(group_label("Connect your phone (works anywhere, even away from home)"))
        card, content = make_card()

        ts_ip = phone_chat.detect_tailscale_ip()
        url = phone_chat.phone_chat_url() or (f"http://{ts_ip}:8765" if ts_ip else "http://127.0.0.1:8765")
        tok = phone_chat.phone_chat_token()
        full_link = f"{url}/?token={tok}" if tok else url

        status_text = (
            f"Tailscale ready ({ts_ip}) — works on Wi-Fi or cellular anywhere."
            if ts_ip
            else "Tailscale not detected yet — install Tailscale on PC & phone to connect away from home."
        )
        status_lbl = label(status_text, "caption")
        status_lbl.setWordWrap(True)
        content.addWidget(status_lbl)

        steps_lbl = label(
            "1. Install Tailscale on your PC and phone (sign into the same account — no router setup needed).\n"
            "2. Click 'Copy Phone Link & Token' below and open it in your phone's browser.\n"
            "3. Optional: Enable Auto-Start so BuddyAI launches automatically when your PC turns on.",
            "caption",
        )
        steps_lbl.setWordWrap(True)
        content.addWidget(steps_lbl)

        row = QHBoxLayout()
        copy_btn = QPushButton("Copy Phone Link & Token")

        def _copy_link():
            import platform_utils
            platform_utils.clipboard_set(full_link)
            copy_btn.setText("Copied!")
            QTimer.singleShot(2000, lambda: copy_btn.setText("Copy Phone Link & Token"))

        copy_btn.clicked.connect(_copy_link)
        row.addWidget(copy_btn)

        if not ts_ip:
            ts_btn = QPushButton("Get Tailscale")
            ts_btn.clicked.connect(lambda: webbrowser.open("https://tailscale.com/download"))
            row.addWidget(ts_btn)

        auto_btn = QPushButton("Enable Auto-Start")

        def _enable_autostart():
            ps1 = Path(__file__).resolve().parent / "scripts" / "autostart_windows.ps1"
            if ps1.is_file():
                subprocess.Popen(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1), "-Action", "Install"],
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                auto_btn.setText("Auto-Start Enabled")

        auto_btn.clicked.connect(_enable_autostart)
        row.addWidget(auto_btn)
        content.addLayout(row)
        self.tools_body.addWidget(card)

    def _fill_tools(self) -> None:
        clear_layout(self.tools_body)
        self._voice_settings()
        self._phone_connect_card()
        self.tools_body.addWidget(group_label("Built-in local capabilities"))
        card, cv = make_card()
        for glyph, title, sub in (
            ("pages", "Files & folders", "List, find, read (text, PDF, Word), create, edit, move and delete files anywhere on this PC."),
            ("screen", "PowerShell & apps", "Run any PowerShell command, scripts, git, npm, python, and open apps or URLs."),
            ("globe", "Web & deep research", "Search the web, read pages, and run multi-step deep research."),
        ):
            card_row(cv, title, label("Active", "caption"), sub=sub, glyph=glyph)
        self.tools_body.addWidget(card)

        import hw_setup
        weak_pc = hw_setup.is_weak_pc()
        rcfg = pc_tools.routing_settings()
        self.tools_body.addWidget(group_label("Safety"))
        card_s, cv_s = make_card()
        pilot_sw = Switch(False)
        pilot_sw.setEnabled(False)
        pilot_sub = "Paused until folder-scoped permissions and file undo are available. Changes require approval."
        card_row(cv_s, "Autopilot", pilot_sw, glyph="shield", sub=pilot_sub)
        from orchestrator.ledger_bridge import ledger_runtime
        ledger_sw = Switch(ledger_runtime.is_enabled())
        ledger_sw.toggled.connect(lambda on: (ledger_runtime.set_enabled(on), self._fill_tools()))
        card_row(cv_s, "LEDGER staged verification (experimental)", ledger_sw, glyph="shield",
                 sub="Batches risky file/shell approvals in SQLite WAL instead of swapping per step.")
        if ledger_runtime.is_enabled():
            pending_rows = ledger_runtime.needs_human()
            if not pending_rows:
                card_row(cv_s, "LEDGER approval queue", label("Empty", "caption"), glyph="pages",
                         sub="No actions waiting for approval.")
            for item in pending_rows[:5]:
                act_box = QWidget()
                ah = QHBoxLayout(act_box)
                ah.setContentsMargins(0, 0, 0, 0)
                ah.setSpacing(6)
                app_btn = QPushButton("Approve")
                rej_btn = QPushButton("Reject")
                aid = int(item["id"])
                app_btn.clicked.connect(lambda _c=False, i=aid: (ledger_runtime.approve(i), self._fill_tools()))
                rej_btn.clicked.connect(lambda _c=False, i=aid: (ledger_runtime.reject(i), self._fill_tools()))
                ah.addWidget(app_btn)
                ah.addWidget(rej_btn)
                card_row(cv_s, f"#{aid} {item['tool']} ({item['agent']})", act_box, glyph="pages",
                         sub=f"{item['reason']} · {str(item['args'])[:80]}")
        self.tools_body.addWidget(card_s)
        self._fill_cloud_card(weak_pc)

        self.tools_body.addWidget(group_label("Task-based model routing"))
        card_r, cv_r = make_card()
        rec_btn = QPushButton("Benchmark PC && recommend")
        rec_btn.clicked.connect(self._open_setup_dialog)
        card_row(cv_r, "Hardware benchmark & model setup", rec_btn, glyph="robot",
                 sub=f"Active chat model: {rcfg['chat_model']} · Benchmarks GPU/VRAM so responses stay fast.")
        heal_btn = QPushButton("Health check && auto-fix")
        heal_btn.clicked.connect(self._run_health_check_dialog)
        card_row(cv_r, "Self-healing & VRAM diagnostics", heal_btn, glyph="shield",
                 sub="Verifies Ollama, GPU offloading, disk/RAM headroom, and auto-fixes common issues.")
        import auto_runtime
        models_dir = auto_runtime.managed_models_dir()
        self.tools_body.addWidget(group_label("Downloaded AI models"))
        card_m, cv_m = make_card()
        open_dir_btn = QPushButton("Open folder")
        open_dir_btn.clicked.connect(lambda: os.startfile(str(models_dir)) if models_dir.exists() else None)
        card_row(cv_m, "Model storage location", open_dir_btn, glyph="folder", sub=str(models_dir))
        detailed = auto_runtime.list_models_detailed()
        if not detailed:
            card_row(cv_m, "No models downloaded yet", sub="Click Benchmark PC & recommend above to install the best model for your PC.")
        for info in detailed:
            mname = info["name"]
            del_btn = QPushButton("Delete")
            del_btn.clicked.connect(lambda _c=False, mn=mname: self._delete_model_clicked(mn))
            kind = "memory embeddings" if info["is_embed"] else "chat / agent model"
            card_row(cv_m, mname, del_btn, glyph="robot", sub=f"{info['size_gb']:.2f} GB · {kind}")
        self.tools_body.addWidget(card_m)
        auto_sw = Switch(rcfg["auto_route"])
        auto_sw.toggled.connect(lambda on: pc_tools.set_routing_setting("auto_route", on))
        card_row(cv_r, "Auto-switch models by task", auto_sw, glyph="shuffle",
                 sub="Loads the specialist model on demand, unloads your chat model to free VRAM, then offloads when done.")
        names = list_chat_models()
        for title, sub, key, glyph in (
            ("Reasoning & research model", "Used for Deep research and complex analysis, strategy, or architecture.",
             "reasoning_model", "globe"),
            ("Coding model", "Used for writing, debugging, reviewing, or refactoring code.",
             "coding_model", "pages"),
        ):
            picker = QComboBox()
            opts = list(names)
            cur = rcfg[key]
            if cur not in opts:
                opts.insert(0, cur)
            picker.addItems(opts)
            picker.setCurrentText(cur)
            picker.currentTextChanged.connect(lambda val, k=key: pc_tools.set_routing_setting(k, val))
            card_row(cv_r, title, picker, glyph=glyph, sub=sub)
        self.tools_body.addWidget(card_r)

        self.tools_body.addWidget(group_label("Add a tool"))
        card_c, cv_c = make_card()
        have = mcp_catalog.installed_ids()
        for srv in mcp_catalog.CATALOG:
            if srv.id in have:
                right = label("Added", "caption")
            else:
                right = QPushButton("Setup guide" if srv.ask == "guide" else "Add")
                right.clicked.connect(lambda _c=False, s=srv: self._add_catalog_server(s))
            card_row(cv_c, srv.name, right, sub=srv.blurb, glyph=srv.glyph)
        self.tools_body.addWidget(card_c)

        self.tools_body.addWidget(group_label("Connected MCP servers"))
        servers = mcp_client.manager.list_servers()
        if not servers:
            card2, cv2 = make_card()
            card_row(cv2, "No MCP servers connected yet",
                     sub="Add any stdio command (npx, uvx, python) or HTTP MCP URL, or paste a standard mcpServers JSON config.")
            self.tools_body.addWidget(card2)
        else:
            card2, cv2 = make_card()
            for s in servers:
                sid = s["id"]
                count, err = mcp_client.manager.server_status(sid)
                detail = s.get("url") if s.get("transport") == "http" else " ".join([s.get("command", ""), *(s.get("args") or [])])
                if err:
                    sub = f"Error: {err[:120]}"
                elif count >= 0:
                    sub = f"{count} tool{'s' if count != 1 else ''} ready \u00b7 {detail[:80]}"
                else:
                    sub = f"Connects on first use \u00b7 {detail[:80]}"
                right = QWidget()
                rh = QHBoxLayout(right)
                rh.setContentsMargins(0, 0, 0, 0)
                rh.setSpacing(6)
                test = QPushButton("Test")
                test.clicked.connect(lambda _c=False, i=sid: self._refresh_mcp(i))
                rem = icon_button("close", "Remove server", 28)
                rem.clicked.connect(lambda _c=False, i=sid: self._remove_mcp(i))
                sw = Switch(bool(s.get("enabled", True)))
                sw.toggled.connect(lambda on, i=sid: self._toggle_mcp(i, on))
                rh.addWidget(test)
                rh.addWidget(sw)
                rh.addWidget(rem)
                card_row(cv2, s["name"], right, sub=sub, glyph="robot")
            self.tools_body.addWidget(card2)

    def _delete_model_clicked(self, model_name: str) -> None:
        import auto_runtime

        ok, msg = auto_runtime.delete_model(model_name)
        self._show_hint(msg)
        if ok:
            self.models = list_chat_models()
            self._fill_tools()

    def _run_health_check_dialog(self) -> None:
        import auto_runtime

        dlg = QDialog(self)
        dlg.setWindowTitle("Buddy AI Health Check & Auto-Fix")
        dlg.setMinimumWidth(520)
        lay = QVBoxLayout(dlg)
        lay.setSpacing(8)
        status = label("Checking Ollama, GPU VRAM, disk, and model health…", "h2", wrap=True)
        lay.addWidget(status)
        body = label("", "caption", wrap=True)
        lay.addWidget(body)
        btns = QHBoxLayout()
        btns.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dlg.accept)
        btns.addWidget(close_btn)
        lay.addLayout(btns)

        class _Sig(QObject):
            done = pyqtSignal(object)

        sig = _Sig(dlg)

        def _render(rep: dict) -> None:
            prof = rep.get("profile") or {}
            specs = rep.get("specs") or {}
            status.setText("All systems healthy" if rep.get("ok") else "Attention needed")
            lines = [
                f"GPU: {specs.get('gpu_name', '?')} ({specs.get('vram_gb', 0):.1f} GB VRAM, {rep.get('free_vram_gb', 0):.1f} GB free)",
                f"RAM: {rep.get('free_ram_gb', 0):.1f} / {specs.get('ram_gb', 0):.1f} GB free · Disk: {rep.get('free_disk_gb', 0):.1f} GB free",
                f"Ollama: {'online' if rep.get('ollama_ok') else 'offline'} ({rep.get('ollama_version') or '?'}) · ctx {prof.get('num_ctx', 0)} · max loaded {prof.get('max_loaded_models', 1)}",
            ]
            loaded = rep.get("loaded_models") or []
            if loaded:
                lines.append("Loaded in memory: " + ", ".join(
                    f"{m['name']} ({m['gpu_pct']:.0f}% GPU)" for m in loaded
                ))
            if rep.get("actions_taken"):
                lines.append("\nAuto-fixes applied:\n- " + "\n- ".join(rep["actions_taken"]))
            if rep.get("warnings"):
                lines.append("\nNotes:\n- " + "\n- ".join(rep["warnings"]))
            body.setText("\n".join(lines))

        sig.done.connect(_render)
        threading.Thread(
            target=lambda: sig.done.emit(auto_runtime.verify_and_heal(auto_start=True)),
            daemon=True,
        ).start()
        dlg.exec()

    def _toggle_mcp(self, sid: str, on: bool) -> None:
        mcp_client.manager.set_enabled(sid, on)
        self._fill_tools()

    def _remove_mcp(self, sid: str) -> None:
        mcp_client.manager.remove_server(sid)
        self._fill_tools()

    def _refresh_mcp(self, sid: str) -> None:
        def go() -> None:
            mcp_client.manager.refresh(sid)
            QTimer.singleShot(0, self._fill_tools)

        threading.Thread(target=go, daemon=True).start()

    def _fill_cloud_card(self, weak_pc: bool) -> None:
        cfg = cloud_brain.settings()
        prov = cloud_brain.provider(cfg["provider"])
        self.tools_body.addWidget(group_label("Cloud brain"))
        card, cv = make_card()
        sw = Switch(cloud_brain.active())
        sw.toggled.connect(self._toggle_cloud)
        sub = ("Chat text goes to the provider you pick. Screenshots and camera frames stay on this PC, "
               "and Buddy answers locally when the cloud can't be reached.")
        if weak_pc:
            sub = "Recommended for this PC: smarter, faster answers than it can run locally. " + sub
        card_row(cv, "Free cloud brain", sw, glyph="globe", sub=sub)

        picker = QComboBox()
        for p in cloud_brain.PROVIDERS:
            picker.addItem(p.name, p.id)
        picker.setCurrentIndex(picker.findData(prov.id))
        picker.currentIndexChanged.connect(
            lambda i: (cloud_brain.save(provider=picker.itemData(i)), self._fill_tools()))
        card_row(cv, "Provider", picker, glyph="shuffle")

        key_box = QWidget()
        kh = QHBoxLayout(key_box)
        kh.setContentsMargins(0, 0, 0, 0)
        kh.setSpacing(6)
        key_ed = QLineEdit(cfg["api_key"])
        key_ed.setEchoMode(QLineEdit.EchoMode.Password)
        key_ed.setPlaceholderText(prov.key_hint)
        key_ed.setFixedWidth(220)
        key_ed.editingFinished.connect(lambda: cloud_brain.save(api_key=key_ed.text().strip()))
        kh.addWidget(key_ed)
        if prov.signup_url:
            get = QPushButton("Get a free key")
            get.clicked.connect(lambda: webbrowser.open(prov.signup_url))
            kh.addWidget(get)
        card_row(cv, "API key", key_box, glyph="shield")

        if prov.id == "custom":
            url_ed = QLineEdit(cfg["base_url"])
            url_ed.setPlaceholderText("https://example.com/v1")
            url_ed.setFixedWidth(300)
            url_ed.editingFinished.connect(lambda: cloud_brain.save(base_url=url_ed.text().strip().rstrip("/")))
            card_row(cv, "Server URL", url_ed, glyph="globe")
        model_ed = QLineEdit(cfg["model"])
        model_ed.setFixedWidth(300)
        model_ed.editingFinished.connect(lambda: cloud_brain.save(model=model_ed.text().strip()))
        test = QPushButton("Test")
        test.clicked.connect(self._test_cloud)
        model_box = QWidget()
        mh = QHBoxLayout(model_box)
        mh.setContentsMargins(0, 0, 0, 0)
        mh.setSpacing(6)
        mh.addWidget(model_ed)
        mh.addWidget(test)
        card_row(cv, "Model", model_box, glyph="robot")
        self.tools_body.addWidget(card)

    def _toggle_cloud(self, on: bool) -> None:
        cfg = cloud_brain.settings()
        if on and not cfg["api_key"]:
            QMessageBox.information(self, "Cloud brain", "Paste an API key first. \u201cGet a free key\u201d opens the sign-up page.")
            self._fill_tools()
            return
        cloud_brain.save(enabled=on)
        self._refresh_footer()

    def _test_cloud(self) -> None:
        def go() -> None:
            err = cloud_brain.test()
            QTimer.singleShot(0, lambda: QMessageBox.information(
                self, "Cloud brain", err or f"Connected. {cloud_brain.settings()['model']} answered."))

        threading.Thread(target=go, daemon=True).start()

    def _add_catalog_server(self, srv: mcp_catalog.CatalogServer) -> None:
        value = ""
        if srv.ask == "guide":
            QMessageBox.information(self, f"{srv.name} setup", "Buddy does not yet support this service’s OAuth sign-in. The official guide will open in your browser.")
            webbrowser.open(srv.setup_url)
            return
        if srv.ask == "folder":
            value = QFileDialog.getExistingDirectory(self, srv.ask_label, str(Path.home()))
            if not value:
                return
        elif srv.ask == "token":
            if QMessageBox.question(self, f"Connect {srv.name}",
                                    "Use a narrowly scoped token. Buddy stores it in its local MCP configuration file and sends it to this service. Continue?",
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
            value, ok = QInputDialog.getText(self, f"Add {srv.name}", srv.ask_label, QLineEdit.EchoMode.Password)
            if not ok or not value.strip():
                return
            value = value.strip()
        runtime = mcp_catalog.missing_runtime(srv)
        if runtime and QMessageBox.question(
                self, f"Add {srv.name}", f"{srv.name} needs {runtime}. Install it now? This takes a minute or two.",
        ) != QMessageBox.StandardButton.Yes:
            return

        def go() -> None:
            try:
                err = mcp_catalog.install_runtime(srv) if runtime else ""
                if err:
                    self.mcp_catalog_finished.emit(srv.name, err)
                    return
                entry = mcp_catalog.add(srv, value)
                _, err = mcp_client.manager.refresh(entry["id"])
                self.mcp_catalog_finished.emit(srv.name, err)
            except Exception as exc:
                self.mcp_catalog_finished.emit(srv.name, str(exc))

        threading.Thread(target=go, daemon=True).start()

    def _catalog_finished(self, name: str, error: str) -> None:
        if self.pages.currentWidget() is self.tools_page:
            self._fill_tools()
        if error:
            QMessageBox.warning(self, f"{name} connection", f"Buddy could not complete the connection. Check the setup and try again.\n\n{error}")

    def _add_mcp_dialog(self) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle("Add MCP server")
        dlg.setMinimumWidth(460)
        v = QVBoxLayout(dlg)
        v.setSpacing(10)
        v.addWidget(label("Name"))
        name_ed = QLineEdit()
        name_ed.setPlaceholderText("e.g. GitHub, Playwright, SQLite")
        v.addWidget(name_ed)
        v.addWidget(label("Type"))
        kind = QComboBox()
        kind.addItems(["Command (stdio)", "URL (HTTP)"])
        v.addWidget(kind)
        target_lbl = label("Command (e.g. npx -y @modelcontextprotocol/server-github)")
        v.addWidget(target_lbl)
        target_ed = QLineEdit()
        target_ed.setPlaceholderText("npx -y @modelcontextprotocol/server-...")
        v.addWidget(target_ed)
        extra_lbl = label("Environment variables (optional, one KEY=VALUE per line)")
        v.addWidget(extra_lbl)
        extra_ed = QPlainTextEdit()
        extra_ed.setFixedHeight(80)
        v.addWidget(extra_ed)

        def on_kind(idx: int) -> None:
            if idx == 0:
                target_lbl.setText("Command (e.g. npx -y @modelcontextprotocol/server-github)")
                target_ed.setPlaceholderText("npx -y @modelcontextprotocol/server-...")
                extra_lbl.setText("Environment variables (optional, one KEY=VALUE per line)")
            else:
                target_lbl.setText("Server URL")
                target_ed.setPlaceholderText("https://example.com/mcp")
                extra_lbl.setText("HTTP headers (optional, one Header: Value per line)")

        kind.currentIndexChanged.connect(on_kind)
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(dlg.reject)
        save = QPushButton("Add && test")
        save.setObjectName("primary")
        save.clicked.connect(dlg.accept)
        row.addWidget(cancel)
        row.addWidget(save)
        v.addLayout(row)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        name = name_ed.text().strip()
        target = target_ed.text().strip()
        if not name or not target:
            return
        if kind.currentIndex() == 0:
            cmd, args = mcp_client.parse_command_line(target)
            env = {}
            for ln in extra_ed.toPlainText().splitlines():
                if "=" in ln:
                    k, val = ln.split("=", 1)
                    env[k.strip()] = val.strip()
            entry = mcp_client.manager.add_server({"name": name, "transport": "stdio", "command": cmd, "args": args, "env": env})
        else:
            headers = {}
            for ln in extra_ed.toPlainText().splitlines():
                if ":" in ln:
                    k, val = ln.split(":", 1)
                    headers[k.strip()] = val.strip()
            entry = mcp_client.manager.add_server({"name": name, "transport": "http", "url": target, "headers": headers})
        self._fill_tools()
        self._refresh_mcp(entry["id"])

    def _import_mcp_dialog(self) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle("Import MCP JSON")
        dlg.setMinimumWidth(480)
        v = QVBoxLayout(dlg)
        v.setSpacing(10)
        v.addWidget(label("Paste standard mcpServers JSON (from Claude Desktop, Cursor, or OpenClaw):"))
        ed = QPlainTextEdit()
        ed.setPlaceholderText('{\n  "mcpServers": {\n    "github": { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"] }\n  }\n}')
        ed.setMinimumHeight(180)
        v.addWidget(ed)
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(dlg.reject)
        imp = QPushButton("Import")
        imp.setObjectName("primary")
        imp.clicked.connect(dlg.accept)
        row.addWidget(cancel)
        row.addWidget(imp)
        v.addLayout(row)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            added = mcp_client.manager.import_json(ed.toPlainText())
            self._fill_tools()
            for entry in added:
                self._refresh_mcp(entry["id"])
        except Exception as e:
            QMessageBox.warning(self, "Import failed", f"Could not parse MCP JSON: {e}")

    def _fill_pages(self) -> None:
        clear_layout(self.pages_body)
        PAGES_DIR.mkdir(parents=True, exist_ok=True)
        files = sorted((p for p in PAGES_DIR.glob("*") if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
        card, cv = make_card()
        if not files:
            card_row(cv, "No pages yet", sub="Pages your agents write, and ones you create, appear here.")
        for p in files:
            open_btn = QPushButton("Open")
            open_btn.clicked.connect(lambda _c=False, path=p: webbrowser.open(path.as_uri()))
            when = time.strftime("%b %d, %I:%M %p", time.localtime(p.stat().st_mtime))
            card_row(cv, p.name, open_btn, sub=when, glyph="pages")
        self.pages_body.addWidget(card)

    def _create_page(self) -> None:
        name, ok = QInputDialog.getText(self, "New page", "File name")
        if not ok or not name.strip():
            return
        fname = name.strip() if name.strip().endswith((".html", ".md")) else f"{name.strip()}.html"
        target = PAGES_DIR / fname
        PAGES_DIR.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_text(
                "<!doctype html><html><body style='font-family:Segoe UI;background:#0a0a0a;color:#f5f5f5;padding:24px'>"
                f"<h1>{html.escape(fname)}</h1></body></html>",
                encoding="utf-8",
            )
        self._fill_pages()

    # ------------------------------------------------------------------ health
    def _check_ollama(self) -> None:
        threading.Thread(target=lambda: self.ollama_state.emit(ollama_online()), daemon=True).start()

    def _on_ollama_state(self, online: bool) -> None:
        self.ollama_ok = online
        self._refresh_footer()
        if self.pages.currentWidget() is self.chat_page:
            self._update_header()

    def closeEvent(self, e) -> None:
        self._screen_timer.stop()
        self._save_all()
        super().closeEvent(e)
