"""Buddy HUD - a small always-on-top panel in the bottom-right corner.

Control bar (always visible, also when collapsed):
  Mic | Camera | Screen | Voice | Wake mode | Talk | Stop
Expanded panel: live status, last exchange, camera/screen preview, activity, memory ticker, text box.
"""
from __future__ import annotations

import os
import sys
import threading

os.environ.setdefault("PYTHONNOUSERSITE", "1")
try:  # trust the Windows certificate store (TLS-inspecting antivirus/proxies)
    import truststore

    truststore.inject_into_ssl()
except Exception:
    pass

import logging
import time

import cv2
from PyQt6.QtCore import QObject, QPoint, QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QColor, QFont, QFontDatabase, QIcon, QImage, QLinearGradient, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import (
    QApplication, QHBoxLayout, QLabel, QLineEdit, QMenu, QPushButton, QScrollArea, QSizePolicy, QSystemTrayIcon,
    QVBoxLayout, QWidget,
)

from config import AUDIO, VOICE, documents_dir
from core import Status, bus, settings, setup_logging, wake_phrase

log = logging.getLogger("jarvis.hud")

WAKE_LABEL = AUDIO.wake_word.strip().title() or "Hey Buddy"

STATUS_STYLE = {
    Status.BOOTING: ("#6b7a99", "Starting up"),
    Status.IDLE: ("#2bb5a0", f"Say \u201c{WAKE_LABEL}\u201d"),
    Status.LISTENING: ("#36e07a", "Listening"),
    Status.TRANSCRIBING: ("#e6c84a", "Transcribing"),
    Status.THINKING: ("#8f7cff", "Thinking"),
    Status.ACTING: ("#ff9f43", "Working"),
    Status.SPEAKING: ("#4cc9ff", "Speaking"),
    Status.ERROR: ("#ff5c5c", "Problem"),
}
PULSING = {Status.LISTENING, Status.THINKING, Status.SPEAKING, Status.ACTING, Status.BOOTING, Status.TRANSCRIBING}

STARTUP_TEXT = (
    f"Say \u201c{WAKE_LABEL}\u201d, then talk. In voice chat, you can interrupt by speaking; "
    f"in wake-word mode, say \u201c{WAKE_LABEL}\u201d or press Stop. Or type below. "
    "I live in the tray: Ctrl+Alt+J hides/shows this panel, Ctrl+Alt+M mutes the mic. "
    "Mention \u201cthis error\u201d, \u201cmy screen\u201d or \u201cwhat am I holding\u201d and I'll look."
)

ICON_FONT = "Segoe Fluent Icons"
GLYPHS = {"mic": "\ue720", "camera": "\ue722", "screen": "\ue7f4", "voice": "\ue767", "stop": "\ue71a",
          "collapse": "\ue70d", "expand": "\ue70e", "close": "\ue711", "send": "\ue724", "workspace": "\ue74c"}

CSS = """
QWidget { color: #F5F5F5; font-family: 'Segoe UI Variable Text', 'Segoe UI'; font-size: 10pt; }
QLabel#title { font-family: 'Segoe UI Variable Display', 'Segoe UI'; font-weight: 600; font-size: 11.5pt; letter-spacing: 0.5px; }
QLabel#status { color: rgba(245,245,245,0.58); font-size: 9pt; }
QLabel#muted { color: rgba(245,245,245,0.48); font-size: 9pt; }
QLabel#you { color: rgba(245,245,245,0.68); }
QLabel#reply { color: #FFFFFF; }
QLabel#ticker { color: rgba(245,245,245,0.55); font-size: 9pt; }
QLabel#hint { color: #FFD60A; font-size: 9pt; }
QLabel#preview { background: #0B0B0C; border: 1px solid rgba(245,245,245,0.08); border-radius: 12px; }
QLineEdit {
    background: #1C1C1E; color: #F5F5F5; border: 1px solid rgba(245,245,245,0.10);
    border-radius: 14px; padding: 7px 12px; selection-background-color: #0A84FF;
}
QLineEdit:focus { border-color: #0A84FF; }
QPushButton { background: transparent; border: none; border-radius: 10px; padding: 0; }
QPushButton:hover { background: rgba(245,245,245,0.08); }
QPushButton#seg { font-size: 8.5pt; padding: 3px 10px; color: rgba(245,245,245,0.58); border-radius: 8px; }
QPushButton#seg:checked { background: rgba(245,245,245,0.12); color: #FFFFFF; }
QScrollArea { background: transparent; border: none; }
QScrollBar:vertical { width: 6px; background: transparent; }
QScrollBar::handle:vertical { background: rgba(245,245,245,0.18); border-radius: 3px; }
QToolTip { color: #F5F5F5; background: #2C2C2E; border: 1px solid rgba(245,245,245,0.12); border-radius: 6px; padding: 4px 8px; }
"""


class Bridge(QObject):
    event = pyqtSignal(str, object)
    hotkey = pyqtSignal(int)


HK_PANEL, HK_MIC, HK_TALK, HK_STOP, HK_STEALTH, HK_QUICK_ASK = 1, 2, 3, 4, 5, 6
HOTKEYS = {HK_PANEL: ord("J"), HK_MIC: ord("M"), HK_TALK: 0x20, HK_STOP: ord("X"), HK_STEALTH: ord("H"), HK_QUICK_ASK: ord("K")}


def start_hotkeys(bridge: Bridge) -> None:
    """Global hotkeys via RegisterHotKey on a dedicated message-loop thread, backed by shortcuts.py."""
    import ctypes
    import threading
    from ctypes import wintypes
    from shortcuts import load_shortcuts, parse_hotkey

    def loop() -> None:
        user32 = ctypes.windll.user32
        for entry in load_shortcuts().values():
            hid = int(entry["id"])
            combo = str(entry["combo"])
            try:
                mods, vk = parse_hotkey(combo)
                if not user32.RegisterHotKey(None, hid, mods, vk):
                    log.warning("hotkey %s is taken by another app", combo)
            except Exception as e:
                log.warning("invalid hotkey %s: %s", combo, e)
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == 0x0312:  # WM_HOTKEY
                bridge.hotkey.emit(int(msg.wParam))

    threading.Thread(target=loop, name="hotkeys", daemon=True).start()


def _jarvis_character() -> tuple[str, str]:
    """Buddy's character identity and colour, as chosen in the Buddy app."""
    import json

    from config import DATA_DIR

    try:
        bots = json.loads((DATA_DIR / "workspace_bots.json").read_text(encoding="utf-8"))
        bot = next(b for b in bots if b.get("id") == "jarvis-main")
        return bot.get("look") or bot["id"], bot.get("color") or "#3B82F6"
    except Exception:
        return "jarvis-main", "#3B82F6"


def make_hud_character():
    from mascot import Mascot

    class HudCharacter(Mascot):
        """Buddy's character in the HUD header; status colour is ignored, pulse means working."""

        def __init__(self) -> None:
            identity, color = _jarvis_character()
            super().__init__(identity, color, 26)

        @property
        def color(self):
            return QColor(self.body_color)

        @color.setter
        def color(self, _value) -> None:
            pass

        @property
        def pulse(self) -> bool:
            return self.force_working

        @pulse.setter
        def pulse(self, on: bool) -> None:
            if on != self.force_working:
                self.identity, self.body_color = _jarvis_character()
            self.force_working = on

    return HudCharacter()


class Orb(QWidget):
    def __init__(self, size: int = 14) -> None:
        super().__init__()
        self.setFixedSize(size + 8, size + 8)
        self.color = QColor(STATUS_STYLE[Status.BOOTING][0])
        self.pulse = True
        self._phase = 0.0
        t = QTimer(self)
        t.timeout.connect(self._tick)
        t.start(40)

    def _tick(self) -> None:
        self._phase = (self._phase + 0.08) % 6.283
        self.update()

    def paintEvent(self, _) -> None:
        import math

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = self.width() / 2
        if self.pulse:
            glow = QColor(self.color)
            glow.setAlphaF(0.25 + 0.2 * math.sin(self._phase))
            p.setBrush(glow)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QRectF(0, 0, self.width(), self.height()))
        p.setBrush(self.color)
        p.drawEllipse(QRectF(r - 6, r - 6, 12, 12))


class IconToggle(QPushButton):
    """Glyph button; when a toggle is OFF it is dimmed with a red slash."""

    def __init__(self, glyph: str, tip: str, toggle: bool = True, size: int = 34) -> None:
        super().__init__(glyph)
        self.setFixedSize(size, size)
        self.setToolTip(tip)
        self.setCheckable(toggle)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        f = QFont(ICON_FONT)
        f.setPixelSize(16)
        self.setFont(f)
        self.danger = False

    def paintEvent(self, e) -> None:
        super().paintEvent(e)
        if self.isCheckable() and not self.isChecked():
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.fillRect(self.rect(), QColor(255, 80, 80, 28))
            p.setPen(QPen(QColor("#ff5c5c"), 2.2))
            m = 9
            p.drawLine(m, m, self.width() - m, self.height() - m)
        elif self.danger:
            p = QPainter(self)
            p.fillRect(self.rect(), QColor(255, 80, 80, 40))


def exclude_from_capture(widget: QWidget, excluded: bool = True) -> None:
    """Hide or show a window to screen recorders (Buddy's own vision included); stays visible on monitor."""
    from platform_utils import set_window_capture_excluded

    try:
        set_window_capture_excluded(int(widget.winId()), excluded)
    except Exception:
        pass


class EdgeGlow(QWidget):
    """Stand-in for the Govee bulb when it can't be reached: a soft glow along the top of the screen."""

    HEIGHT = 10

    def __init__(self) -> None:
        super().__init__(None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool
                         | Qt.WindowType.WindowTransparentForInput | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.color = QColor(0, 0, 0)

    def set_color(self, rgb) -> None:
        if rgb is None:
            self.hide()
            return
        self.color = QColor(*rgb)
        if not self.isVisible():
            g = QApplication.primaryScreen().geometry()
            self.setGeometry(g.x(), g.y(), g.width(), self.HEIGHT)
            self.show()
            exclude_from_capture(self)
        self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        grad = QLinearGradient(0, 0, 0, self.height())
        top, bottom = QColor(self.color), QColor(self.color)
        top.setAlpha(230)
        bottom.setAlpha(0)
        grad.setColorAt(0, top)
        grad.setColorAt(1, bottom)
        p.fillRect(self.rect(), grad)
        p.end()


class GhostCursor(QWidget):
    """Buddy's own pointer: a click-through overlay that glides to each target while the agent works."""

    ACCENT = QColor("#4cc9ff")

    def __init__(self) -> None:
        super().__init__(None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool
                         | Qt.WindowType.WindowTransparentForInput | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.pos_now: QPointF | None = None
        self._src = self._dst = QPointF()
        self._t0 = 0.0
        self._glide_s = 0.26
        self.label = ""
        self.ripples: list[tuple[QPointF, float]] = []
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.update)
        self._hide_timer = QTimer(self, singleShot=True)
        self._hide_timer.timeout.connect(lambda: (self._timer.stop(), self.hide()))

    @staticmethod
    def _to_logical(px: int, py: int):
        """Physical screen pixels -> (QScreen, logical point)."""
        for s in QApplication.screens():
            g, dpr = s.geometry(), s.devicePixelRatio()
            if g.x() <= px < g.x() + g.width() * dpr and g.y() <= py < g.y() + g.height() * dpr:
                return s, QPointF(g.x() + (px - g.x()) / dpr, g.y() + (py - g.y()) / dpr)
        s = QApplication.primaryScreen()
        return s, QPointF(px, py)

    def begin(self) -> None:
        self._hide_timer.stop()
        self.pos_now = None
        self.label = "taking control"

    def move_to(self, px: int, py: int, label: str) -> None:
        screen, pt = self._to_logical(px, py)
        if self.geometry() != screen.geometry():
            self.setGeometry(screen.geometry())
        local = pt - QPointF(self.geometry().topLeft())
        if self.pos_now is None:
            self.pos_now = local + QPointF(-60, -40)
        self._src, self._dst, self._t0 = QPointF(self.pos_now), local, time.time()
        self.label = label[:48]
        if not self.isVisible():
            self.show()
            exclude_from_capture(self)
        self._timer.start(16)

    def click(self) -> None:
        if self.pos_now is not None:
            self.ripples.append((QPointF(self._dst), time.time()))

    def finish(self) -> None:
        self.label = ""
        self._hide_timer.start(700)

    def paintEvent(self, _) -> None:
        import math

        now = time.time()
        k = min(1.0, (now - self._t0) / self._glide_s)
        k = 1 - (1 - k) ** 3
        self.pos_now = self._src + (self._dst - self._src) * k
        self.ripples = [(c, t) for c, t in self.ripples if now - t < 0.5]
        if k >= 1 and not self.ripples:
            self._timer.setInterval(120)  # idle: slow tick just for the glow pulse
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        for c, t in self.ripples:
            a = (now - t) / 0.5
            col = QColor(self.ACCENT)
            col.setAlphaF(0.8 * (1 - a))
            p.setPen(QPen(col, 2.5))
            p.setBrush(Qt.BrushStyle.NoBrush)
            r = 6 + 26 * a
            p.drawEllipse(c, r, r)
        x, y = self.pos_now.x(), self.pos_now.y()
        glow = QColor(self.ACCENT)
        glow.setAlphaF(0.22 + 0.08 * math.sin(now * 5))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(glow)
        p.drawEllipse(QPointF(x + 6, y + 8), 17, 17)
        from PyQt6.QtGui import QPolygonF

        arrow = QPolygonF([QPointF(x + dx, y + dy) for dx, dy in ((0, 0), (0, 21), (5.5, 16), (9.5, 24.5), (13, 23), (9, 14.5), (16, 14.5))])
        p.setBrush(self.ACCENT)
        p.setPen(QPen(QColor("#ffffff"), 1.6))
        p.drawPolygon(arrow)
        if self.label:
            f = QFont("Segoe UI")
            f.setPixelSize(12)
            f.setBold(True)
            p.setFont(f)
            text = f"Buddy \u00b7 {self.label}"
            w = p.fontMetrics().horizontalAdvance(text) + 18
            bx = x + 22 if x + 22 + w < self.width() else x - w - 8
            box = QRectF(bx, y + 18, w, 22)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(12, 16, 24, 215))
            p.drawRoundedRect(box, 11, 11)
            p.setPen(QColor("#e8f7ff"))
            p.drawText(box, Qt.AlignmentFlag.AlignCenter, text)
        p.end()


AGENT_COLORS = {"Cyan": "#4cc9ff", "Magenta": "#ff5cc8", "Lime": "#7dff6a", "Amber": "#ffb84c", "Desktop": "#e8edf5"}


class JobsPanel(QWidget):
    """Running agent jobs, one row each with its own stop button (always visible, also when collapsed)."""

    def __init__(self, on_stop) -> None:
        super().__init__()
        self.on_stop = on_stop
        self.jobs: list[dict] = []
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(0, 0, 0, 0)
        self.box.setSpacing(3)
        self.rows: dict[int, QLabel] = {}
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self.hide()

    def set_jobs(self, jobs: list[dict]) -> None:
        now = time.time()
        self.jobs = [{**j, "t0": now - j["secs"]} for j in jobs]
        while self.box.count():
            w = self.box.takeAt(0).widget()
            if w:
                w.deleteLater()
        self.rows.clear()
        for j in self.jobs:
            row = QWidget()
            h = QHBoxLayout(row)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(4)
            lbl = QLabel()
            lbl.setObjectName("muted")
            lbl.setToolTip(j["goal"])
            h.addWidget(lbl, 1)
            stop = IconToggle(GLYPHS["stop"], f"Stop job {j['id']}: {j['goal'][:80]}", toggle=False, size=24)
            stop.danger = True
            stop.clicked.connect(lambda _=False, i=j["id"]: self.on_stop(i))
            h.addWidget(stop)
            self.box.addWidget(row)
            self.rows[j["id"]] = lbl
        if len(self.jobs) > 1:
            all_btn = QPushButton("Stop all agents")
            all_btn.setObjectName("seg")
            all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            all_btn.clicked.connect(lambda: self.on_stop(None))
            self.box.addWidget(all_btn, 0, Qt.AlignmentFlag.AlignRight)
        self._tick()
        self.setVisible(bool(self.jobs))
        self._timer.start(1000) if self.jobs else self._timer.stop()

    def _tick(self) -> None:
        now = time.time()
        for j in self.jobs:
            lbl = self.rows.get(j["id"])
            if not lbl:
                continue
            dots = " ".join(f"<span style='color:{AGENT_COLORS.get(a, '#e8edf5')}'>\u25cf</span>" for a in j["agents"])
            goal = f"\u23f0 {j['routine']}" if j.get("routine") else j["goal"]
            goal = goal if len(goal) <= 46 else goal[:45] + "\u2026"
            lbl.setText(f"<b style='color:#ff9f43'>Job {j['id']}</b> {dots} {goal} "
                        f"<span style='color:#6b7a99'>\u00b7 {j['stage']} \u00b7 {int(now - j['t0'])}s</span>")


class Hud(QWidget):
    def __init__(self, app: QApplication) -> None:
        super().__init__()
        self.app = app
        self.jarvis = None
        self.routines: list[dict] = []
        self.teaching = False
        self.status = Status.BOOTING
        self._drag: QPoint | None = None
        self._ticker_items: list[str] = []
        self._ticker_i = 0
        self._reply_text = ""

        self.setWindowTitle("Buddy")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setStyleSheet(CSS)
        self._build()
        self._apply_settings()

        self.bridge = Bridge()
        self.bridge.event.connect(self._on_event)
        self.bridge.hotkey.connect(self.on_hotkey)
        bus.on("*", lambda ev: self.bridge.event.emit(ev[0], ev[1]))

        self._ticker_timer = QTimer(self)
        self._ticker_timer.timeout.connect(self._rotate_ticker)
        self._ticker_timer.start(4500)
        self._preview_timer = QTimer(self)
        self._preview_timer.timeout.connect(self._update_preview)
        self._preview_timer.start(150)
        self._hint_timer = QTimer(self)
        self._hint_timer.setSingleShot(True)
        self._hint_timer.timeout.connect(lambda: self.hint.hide())
        self.ghost = GhostCursor()
        self.glow = EdgeGlow()
        self._make_tray()

    # ------------------------------------------------------------------ layout
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(8)

        header = QHBoxLayout()
        header.setSpacing(6)
        self.orb = make_hud_character()
        title = QLabel("Buddy")
        title.setObjectName("title")
        self.status_lbl = QLabel("Starting up")
        self.status_lbl.setObjectName("status")
        self.btn_workspace = IconToggle(GLYPHS["workspace"], "Open BuddyAI Workspace (Bots, Computers, Routines, Apps, Pages)", toggle=False, size=26)
        self.btn_workspace.clicked.connect(self.open_workspace_window)
        self.btn_collapse = IconToggle(GLYPHS["collapse"], "Collapse / expand", toggle=False, size=26)
        self.btn_collapse.clicked.connect(self.toggle_collapsed)
        self.btn_close = IconToggle(GLYPHS["close"], "Hide (keeps running in the tray; Ctrl+Alt+J to reopen)", toggle=False, size=26)
        self.btn_close.clicked.connect(lambda: settings.set("hud_visible", False))
        header.addWidget(self.orb)
        header.addWidget(title)
        header.addWidget(self.status_lbl, 1)
        header.addWidget(self.btn_workspace)
        header.addWidget(self.btn_collapse)
        header.addWidget(self.btn_close)
        outer.addLayout(header)

        # ---- expandable body
        self.body = QWidget()
        body = QVBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(6)

        self.boot_lbl = QLabel("Booting...")
        self.boot_lbl.setObjectName("muted")
        body.addWidget(self.boot_lbl)

        convo = QWidget()
        convo.setStyleSheet("background: transparent;")
        cv = QVBoxLayout(convo)
        cv.setContentsMargins(0, 0, 4, 0)
        cv.setSpacing(4)
        self.you_lbl = QLabel("")
        self.you_lbl.setObjectName("you")
        self.reply_lbl = QLabel(STARTUP_TEXT)
        self.reply_lbl.setObjectName("reply")
        for lbl in (self.you_lbl, self.reply_lbl):
            lbl.setWordWrap(True)
            lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        cv.addWidget(self.you_lbl)
        cv.addWidget(self.reply_lbl)
        cv.addStretch(1)
        self.scroll = QScrollArea()
        self.scroll.setWidget(convo)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setFixedHeight(120)
        self.scroll.viewport().setAutoFillBackground(False)
        self.scroll.viewport().setStyleSheet("background: transparent;")
        body.addWidget(self.scroll)

        seg = QHBoxLayout()
        seg.setSpacing(2)
        lbl = QLabel("Preview")
        lbl.setObjectName("muted")
        seg.addWidget(lbl)
        seg.addStretch(1)
        self.seg_btns: dict[str, QPushButton] = {}
        for key, text in (("off", "Off"), ("camera", "Camera"), ("screen", "Screen")):
            b = QPushButton(text)
            b.setObjectName("seg")
            b.setCheckable(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.clicked.connect(lambda _=False, k=key: settings.set("preview", k))
            seg.addWidget(b)
            self.seg_btns[key] = b
        body.addLayout(seg)
        self.preview = QLabel()
        self.preview.setObjectName("preview")
        self.preview.setFixedSize(356, 200)
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        body.addWidget(self.preview)

        self.activity_lbl = QLabel("\u25b8 waiting for activity")
        self.activity_lbl.setObjectName("muted")
        self.activity_lbl.setWordWrap(True)
        body.addWidget(self.activity_lbl)
        self.ticker = QLabel("Memory: nothing learned yet")
        self.ticker.setObjectName("ticker")
        self.ticker.setWordWrap(True)
        body.addWidget(self.ticker)
        self.hint = QLabel("")
        self.hint.setObjectName("hint")
        self.hint.setWordWrap(True)
        self.hint.hide()
        body.addWidget(self.hint)

        from workspace_ui import CircleButton

        pill = QWidget()
        pill.setObjectName("hudComposer")
        pill.setStyleSheet(
            "QWidget#hudComposer{background:#1A1A1A;border:1px solid rgba(245,245,245,0.10);border-radius:20px;}"
            "QLineEdit{background:transparent;border:none;padding:4px 2px;}"
        )
        row = QHBoxLayout(pill)
        row.setContentsMargins(6, 4, 4, 4)
        row.setSpacing(4)
        self.btn_hud_plus = CircleButton("plus", "Open Buddy", 30)
        self.btn_hud_plus.clicked.connect(self.open_workspace_window)
        row.addWidget(self.btn_hud_plus)
        self.input = QLineEdit()
        self.input.setPlaceholderText("Message Buddy")
        self.input.returnPressed.connect(self._send_text)
        self.input.textChanged.connect(lambda _t: self._sync_hud_primary())
        row.addWidget(self.input, 1)
        hud_mic = IconToggle(GLYPHS["mic"], "Talk (push to talk)", toggle=False, size=30)
        hud_mic.clicked.connect(lambda: self.jarvis and self.jarvis.push_to_talk())
        row.addWidget(hud_mic)
        self.btn_hud_primary = CircleButton("voice", "Start voice chat", 30)
        self.btn_hud_primary.clicked.connect(self._hud_primary)
        row.addWidget(self.btn_hud_primary)
        body.addWidget(pill)
        self._sync_hud_primary()
        outer.addWidget(self.body)

        self.jobs_panel = JobsPanel(lambda job_id: self.jarvis and self.jarvis.stop_job(job_id))
        outer.addWidget(self.jobs_panel)
        self.video_jobs = QVBoxLayout()
        self.video_jobs.setContentsMargins(4, 0, 4, 0)
        outer.addLayout(self.video_jobs)
        self._video_rows = None
        self._video_timer = QTimer(self)
        self._video_timer.timeout.connect(self._refresh_video_jobs)
        self._video_timer.start(1500)

        # ---- control bar (always visible)
        bar = QHBoxLayout()
        bar.setSpacing(2)
        self.btn_mic = IconToggle(GLYPHS["mic"], "Microphone on/off")
        self.btn_cam = IconToggle(GLYPHS["camera"], "Camera on/off (releases the webcam)")
        self.btn_screen = IconToggle(GLYPHS["screen"], "Screen awareness on/off")
        self.btn_voice = IconToggle(GLYPHS["voice"], "Spoken replies on/off")
        self.btn_wake = QPushButton("Wake")
        self.btn_wake.setCheckable(True)
        self.btn_wake.setFixedSize(52, 34)
        self.btn_wake.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_wake.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_wake.setToolTip(
            f"Wake word mode: '{WAKE_LABEL}' required. Click for open mic (always listening)."
        )
        self.btn_talk = QPushButton("Talk")
        self.btn_talk.setFixedSize(48, 30)
        self.btn_talk.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_talk.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_talk.setToolTip("Talk now (no wake word needed)")
        self.btn_talk.setStyleSheet(
            "QPushButton{font-size:8.5pt;font-weight:600;color:#121212;background:#F5F5F5;border-radius:15px;}"
            "QPushButton:hover{background:#DBDBDB;}"
        )
        self.btn_stop = IconToggle(GLYPHS["stop"], "Stop speaking / cancel", toggle=False)
        self.btn_stop.danger = True

        self.btn_mic.clicked.connect(lambda c: settings.set("mic_enabled", c))
        self.btn_cam.clicked.connect(lambda c: settings.set("camera_enabled", c))
        self.btn_screen.clicked.connect(lambda c: settings.set("screen_enabled", c))
        self.btn_voice.clicked.connect(lambda c: self._set_voice(c))
        self.btn_wake.clicked.connect(lambda c: settings.set("wake_word_required", c))
        self.btn_talk.clicked.connect(lambda: self.jarvis and self.jarvis.push_to_talk())
        self.btn_stop.clicked.connect(lambda: self.jarvis and self.jarvis.stop())
        for w in (self.btn_mic, self.btn_cam, self.btn_screen, self.btn_voice, self.btn_wake):
            bar.addWidget(w)
        bar.addStretch(1)
        bar.addWidget(self.btn_talk)
        bar.addWidget(self.btn_stop)
        outer.addLayout(bar)
        self.setFixedWidth(380)

    def _set_voice(self, on: bool) -> None:
        settings.set("tts_enabled", on)
        if not on and self.jarvis:
            self.jarvis.audio.speaker.stop()

    def _apply_settings(self) -> None:
        self.btn_mic.setChecked(settings.mic_enabled)
        self.btn_cam.setChecked(settings.camera_enabled)
        self.btn_screen.setChecked(settings.screen_enabled)
        self.btn_voice.setChecked(settings.tts_enabled)
        self.btn_wake.setChecked(settings.wake_word_required)
        self.btn_wake.setText("Wake" if settings.wake_word_required else "Voice")
        self.btn_wake.setStyleSheet(
            "QPushButton{font-size:8.5pt;font-weight:600;border-radius:15px;color:%s;background:%s;}"
            % (("rgba(245,245,245,0.7)", "rgba(245,245,245,0.08)") if settings.wake_word_required else ("#0B0B0C", "#30D158"))
        )
        for k, b in self.seg_btns.items():
            b.setChecked(settings.preview == k)
        self.preview.setVisible(settings.preview != "off")
        self.body.setVisible(not settings.hud_collapsed)
        self.btn_collapse.setText(GLYPHS["expand"] if settings.hud_collapsed else GLYPHS["collapse"])
        for b in (self.btn_mic, self.btn_cam, self.btn_screen, self.btn_voice):
            b.update()
        self._refresh_status()
        layout_key = (settings.hud_collapsed, settings.preview != "off")
        if layout_key != getattr(self, "_layout_key", None):
            self._layout_key = layout_key
            QTimer.singleShot(0, self._reanchor)

    def toggle_collapsed(self) -> None:
        settings.set("hud_collapsed", not settings.hud_collapsed)

    # ------------------------------------------------------------------ geometry
    def _reanchor(self) -> None:
        self.adjustSize()
        scr = (self.screen() or self.app.primaryScreen()).availableGeometry()
        if settings.hud_x >= 0 and settings.hud_y >= 0:
            # keep the bottom edge where the user dragged it so collapsing shrinks downward
            x = min(settings.hud_x, scr.right() - self.width())
            y = min(settings.hud_y - self.height(), scr.bottom() - self.height())
            self.move(max(scr.left(), x), max(scr.top(), y))
        else:
            self.move(scr.right() - self.width() - 16, scr.bottom() - self.height() - 16)

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setBrush(QColor(20, 20, 22, 242))
        p.setPen(QPen(QColor(245, 245, 245, 26), 1))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 18, 18)

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e) -> None:
        if self._drag is not None:
            self.move(e.globalPosition().toPoint() - self._drag)

    def mouseReleaseEvent(self, _) -> None:
        if self._drag is not None:
            self._drag = None
            settings.set("hud_x", self.x())
            settings.set("hud_y", self.y() + self.height())

    def mouseDoubleClickEvent(self, _) -> None:
        settings.set("hud_x", -1)
        settings.set("hud_y", -1)
        self._reanchor()

    # ------------------------------------------------------------------ tray / background mode
    @staticmethod
    def _orb_icon(color: str, ring: bool = False) -> QIcon:
        pm = QPixmap(64, 64)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        glow = QColor(color)
        glow.setAlpha(90)
        p.setBrush(glow)
        p.drawEllipse(2, 2, 60, 60)
        p.setBrush(QColor(color))
        p.drawEllipse(10, 10, 44, 44)
        p.setBrush(QColor("#0e121b"))
        p.drawEllipse(23, 23, 18, 18)
        if ring:  # mic muted: red slash
            p.setPen(QPen(QColor("#ff5c5c"), 7))
            p.drawLine(10, 54, 54, 10)
        p.end()
        return QIcon(pm)

    def _make_tray(self) -> None:
        icon = self._orb_icon(STATUS_STYLE[Status.BOOTING][0])
        self.app.setWindowIcon(icon)
        self.tray = QSystemTrayIcon(icon, self)
        self.tray.setToolTip("Buddy \u2013 starting")
        menu = QMenu()
        menu.addAction("Show panel\tCtrl+Alt+J", self.toggle_visible)
        menu.addAction("Open Workspace Command Center", self.open_workspace_window)
        menu.addAction("Talk now\tCtrl+Alt+Space", lambda: self.jarvis and self.jarvis.push_to_talk())
        menu.addAction("Stop (speech or task)\tCtrl+Alt+X", lambda: self.jarvis and self.jarvis.stop())
        jobs_menu = menu.addMenu("Agent jobs")
        jobs_menu.aboutToShow.connect(lambda: self._fill_jobs_menu(jobs_menu))
        routines_menu = menu.addMenu("Routines (scheduled checks)")
        routines_menu.aboutToShow.connect(lambda: self._fill_routines_menu(routines_menu))
        self.teach_action = menu.addAction("Teach Buddy a skill (show it once)\u2026", self._toggle_teach)
        menu.addAction("Open Buddy workspace folder", self._open_workspace)
        menu.addAction("Phone chat URL", self._show_phone_chat_url)
        menu.addSeparator()
        self.tray_toggles: dict[str, QAction] = {}
        for key, label in (
            ("mic_enabled", "Microphone\tCtrl+Alt+M"), ("camera_enabled", "Camera"), ("screen_enabled", "Screen awareness"),
            ("tts_enabled", "Spoken replies"), ("wake_word_required", f"Require \u201c{wake_phrase()}\u201d"), ("sfx_enabled", "Sound effects"),
            ("agents_watch", "Watch agents work (tiled windows, own cursors)"),
            ("agent_browser_visible", "Show agent browser (to sign in to Gmail etc.)"),
            ("light_enabled", "Govee light shows Buddy status"), ("light_screen_sync", "Govee light follows screen when idle"),
            ("hide_from_capture", "Hide from screen recorders"),
            ("shortcuts_enabled", "Enable global keyboard shortcuts"),
        ):
            act = QAction(label, menu, checkable=True)
            act.triggered.connect(lambda c, k=key: settings.set(k, c))
            menu.addAction(act)
            self.tray_toggles[key] = act
        voices = menu.addMenu("Voice")
        self.voice_actions: dict[str, QAction] = {}
        for name in VOICE.available():
            act = QAction(name.title(), voices, checkable=True)
            act.triggered.connect(lambda _c, n=name: settings.set("voice", n))
            voices.addAction(act)
            self.voice_actions[name] = act
        voices.aboutToShow.connect(lambda: [a.setChecked(n == settings.voice) for n, a in self.voice_actions.items()])
        menu.addSeparator()
        menu.addAction("New conversation (keep memory)", lambda: self.jarvis and self.jarvis.brain.reset_conversation())
        menu.addAction("Quit Buddy", self.quit)
        menu.aboutToShow.connect(lambda: [a.setChecked(getattr(settings, k)) for k, a in self.tray_toggles.items()])
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda r: self.toggle_visible() if r == QSystemTrayIcon.ActivationReason.Trigger else None
        )
        self.tray.show()
        bus.on("setting:hide_from_capture", lambda v: QTimer.singleShot(0, lambda: self._apply_capture_privacy(bool(v))))

    def _fill_jobs_menu(self, m: QMenu) -> None:
        m.clear()
        jobs = self.jobs_panel.jobs
        if not jobs:
            m.addAction("No agent jobs running").setEnabled(False)
            return
        now = time.time()
        for j in jobs:
            goal = j["goal"] if len(j["goal"]) <= 60 else j["goal"][:59] + "\u2026"
            m.addAction(f"Stop job {j['id']}: {goal}  ({int(now - j['t0'])}s, {len(j['agents'])} agents)",
                        lambda i=j["id"]: self.jarvis and self.jarvis.stop_job(i))
        m.addSeparator()
        m.addAction("Stop all agents", lambda: self.jarvis and self.jarvis.stop_job(None))

    def _fill_routines_menu(self, m: QMenu) -> None:
        m.clear()
        if not self.routines:
            m.addAction("No routines yet \u2013 ask Buddy to set one up").setEnabled(False)
            return
        for r in self.routines:
            sub = m.addMenu(("\u23f0 " if r["enabled"] else "\u23f8 ") + r["name"])
            info = sub.addAction(r["line"])
            info.setEnabled(False)
            sub.addAction("Run now", lambda n=r["name"]: self.jarvis and self.jarvis.routine_cmd("run", n))
            sub.addAction("Pause" if r["enabled"] else "Resume",
                          lambda n=r["name"], on=r["enabled"]: self.jarvis and self.jarvis.routine_cmd("pause" if on else "resume", n))

    def _toggle_teach(self) -> None:
        if self.jarvis:
            self.jarvis.teach_cmd("stop" if self.teaching else "start")

    @staticmethod
    def _open_workspace() -> None:
        path = str(documents_dir() / "workspace")
        os.makedirs(path, exist_ok=True)
        os.startfile(path)

    def open_workspace_window(self) -> None:
        if not hasattr(self, "_workspace_win") or self._workspace_win is None:
            from workspace_ui import WorkspaceWindow
            self._workspace_win = WorkspaceWindow(self.jarvis)
        else:
            self._workspace_win.set_jarvis(self.jarvis)
        self._workspace_win.show()
        self._workspace_win.raise_()
        self._workspace_win.activateWindow()

    def _show_phone_chat_url(self) -> None:
        """Copy phone-chat URL + token hint to clipboard and show a tray balloon."""
        try:
            from phone_chat import AUTH_PATH, phone_chat_token, phone_chat_url
            url = phone_chat_url()
            if not url:
                self.tray.showMessage("Buddy", "Phone chat is not running yet (still booting, or disabled).",
                                      QSystemTrayIcon.MessageIcon.Warning, 5000)
                return
            token = phone_chat_token()
            tip = f"{url}\nToken: {token}\n(also in {AUTH_PATH})"
            QApplication.clipboard().setText(f"{url}\n{token}")
            self.tray.showMessage("Phone chat URL (copied)", tip, QSystemTrayIcon.MessageIcon.Information, 8000)
            bus.emit("toast", f"Phone chat: {url}")
        except Exception as e:
            self.tray.showMessage("Buddy", f"Phone chat: {e}", QSystemTrayIcon.MessageIcon.Warning, 5000)

    def _refresh_tray(self) -> None:
        color, label = STATUS_STYLE.get(self.status, STATUS_STYLE[Status.IDLE])
        self.tray.setIcon(self._orb_icon(color, ring=not settings.mic_enabled))
        self.tray.setToolTip(f"Buddy \u2013 {self.status_lbl.text()}  (Ctrl+Alt+J panel)")

    def toggle_visible(self) -> None:
        settings.set("hud_visible", not self.isVisible())

    def showEvent(self, e) -> None:
        super().showEvent(e)
        exclude_from_capture(self, bool(settings.hide_from_capture))

    def _apply_capture_privacy(self, excluded: bool) -> None:
        for w in QApplication.topLevelWidgets():
            if w.isWindow():
                exclude_from_capture(w, bool(excluded))

    def _apply_visibility(self) -> None:
        if settings.hud_visible and not self.isVisible():
            self.show()
            self._reanchor()
        elif not settings.hud_visible and self.isVisible():
            self.hide()

    def on_hotkey(self, hid: int) -> None:
        if not settings.shortcuts_enabled:
            return
        if hid == HK_PANEL:
            self.toggle_visible()
        elif hid == HK_MIC:
            settings.set("mic_enabled", not settings.mic_enabled)
        elif hid == HK_TALK and self.jarvis:
            self.jarvis.push_to_talk()
        elif hid == HK_STOP and self.jarvis:
            self.jarvis.stop()
        elif hid == HK_STEALTH:
            settings.set("hide_from_capture", not settings.hide_from_capture)
        elif hid == HK_QUICK_ASK:
            settings.set("hud_visible", True)
            self.activateWindow()
            self.input.setFocus()

    def quit(self) -> None:
        if self.jarvis:
            self.jarvis.shutdown()
        self.tray.hide()
        self.app.quit()

    # ------------------------------------------------------------------ events
    def _send_text(self) -> None:
        text = self.input.text().strip()
        if text and self.jarvis:
            self.input.clear()
            self.jarvis.send_text(text)

    def _sync_hud_primary(self) -> None:
        from mascot import bubble_color

        _identity, color = _jarvis_character()
        voice_on = settings.mic_enabled and not settings.wake_word_required
        if self.input.text().strip():
            self.btn_hud_primary.set_kind("send", bubble_color(color))
            self.btn_hud_primary.set_live(False)
            self.btn_hud_primary.setToolTip("Send")
        else:
            self.btn_hud_primary.set_kind("voice", bubble_color(color))
            self.btn_hud_primary.set_live(voice_on)
            self.btn_hud_primary.setToolTip("End voice chat" if voice_on else "Start voice chat")

    def _hud_primary(self) -> None:
        if self.input.text().strip():
            self._send_text()
            return
        voice_on = settings.mic_enabled and not settings.wake_word_required
        if voice_on:
            settings.set("wake_word_required", True)
            if self.jarvis:
                self.jarvis.stop()
        else:
            settings.set("mic_enabled", True)
            settings.set("tts_enabled", True)
            settings.set("wake_word_required", False)
            if self.jarvis:
                self.jarvis.push_to_talk()

    def _refresh_status(self, detail: str = "") -> None:
        color, label = STATUS_STYLE.get(self.status, STATUS_STYLE[Status.IDLE])
        if self.status == Status.IDLE:
            label = f'Say “{wake_phrase()}”'
            if not settings.mic_enabled:
                label = "Mic muted \u2013 type below"
            elif not settings.wake_word_required:
                label = "Open mic \u2013 just talk"
        self.status_lbl.setText(label + (f" \u00b7 {detail}" if detail and self.status != Status.IDLE else ""))
        self.orb.color = QColor(color)
        self.orb.pulse = self.status in PULSING
        self.update()
        if hasattr(self, "tray"):
            self._refresh_tray()

    def _on_event(self, name: str, payload) -> None:
        if name == "status":
            self.status = payload["status"]
            self._refresh_status(payload.get("detail", ""))
        elif name == "settings":
            self._apply_settings()
            self._apply_visibility()
            self._sync_hud_primary()
        elif name == "boot":
            self.boot_lbl.setText(payload)
            self.tray.setToolTip(f"Buddy \u2013 {payload}")
        elif name == "boot_done":
            self.boot_lbl.setText(
                f"{payload['model']} \u00b7 voice: {payload['voice']} \u00b7 {payload['facts']} facts, {payload['episodes']} memories"
            )
            if not self.isVisible():
                self.tray.showMessage(
                    "Buddy is online",
                    f"Running in the background. Say \u201c{WAKE_LABEL}\u201d.\nCtrl+Alt+J panel \u00b7 Ctrl+Alt+M mute \u00b7 Ctrl+Alt+Space talk",
                    self._orb_icon(STATUS_STYLE[Status.IDLE][0]), 6000,
                )
        elif name == "toast" and not self.isVisible():
            self.tray.showMessage("Buddy", str(payload), QSystemTrayIcon.MessageIcon.Warning, 6000)
        elif name == "agent_start":
            self.ghost.begin()
            self._show_hint(f"\u25b6 Taking control: {payload['goal'][:110]}  (Ctrl+Alt+X or say \u201cstop\u201d)", 10000)
        elif name == "jobs":
            self.jobs_panel.set_jobs(payload)
            QTimer.singleShot(0, self._reanchor)
        elif name == "job_start" and not self.isVisible() and not payload.get("quiet"):
            self.tray.showMessage("Buddy agents", f"Job {payload['id']} started: {payload['goal'][:120]}\n"
                                  "Stop it from the tray menu \u2192 Agent jobs.", self._orb_icon("#ff9f43"), 4000)
        elif name == "alert":
            self._show_hint(f"\U0001f514 {payload['title']}: {payload['text'][:200]}", 15000)
            self.tray.showMessage(f"Buddy \u2013 {payload['title']}", payload["text"][:250], self._orb_icon("#ffd479"), 10000)
        elif name == "team_board":
            self.activity_lbl.setText(f"\u25b8 Job {payload['job']} \u00b7 {payload['from']}: {payload['text'][:140]}")
        elif name == "routines":
            self.routines = payload
        elif name == "teach_state":
            self.teaching = bool(payload)
            self.teach_action.setText("Done teaching \u2013 save the skill" if self.teaching else "Teach Buddy a skill (show it once)\u2026")
            if self.teaching:
                self._show_hint("\u25cf Recording: do the task once in the Buddy window, then say \u201cdone teaching\u201d.", 12000)
        elif name == "agent_cursor":
            self.ghost.move_to(payload["x"], payload["y"], payload["label"])
        elif name == "agent_click":
            self.ghost.click()
        elif name == "agent_end":
            self.ghost.finish()
        elif name == "light_frame":
            self.glow.set_color(payload)
        elif name == "user_text":
            shown = (
                "(you waved at the camera)" if payload.startswith("[Gesture]")
                else "(you're back at the desk)" if payload.startswith("[Presence]")
                else f"(task) {payload[7:]}" if payload.startswith("[Task] ") else payload
            )
            self.you_lbl.setText(f"<b>You</b> \u2014 {shown}")
            self._reply_text = ""
            self.reply_lbl.setText("\u2026")
        elif name == "reply_delta":
            self._reply_text += payload
            self.reply_lbl.setText(self._reply_text)
            self.scroll.verticalScrollBar().setValue(self.scroll.verticalScrollBar().maximum())
        elif name == "reply_reset":
            self._reply_text = ""
        elif name == "reply_done":
            if payload and payload.startswith("Error:"):
                self.reply_lbl.setText(payload)
            elif payload:
                self.reply_lbl.setText(payload)
        elif name == "tool":
            self._show_hint(f"\u2699 {payload['name'].replace('_', ' ')}: " + ", ".join(f"{k}={v}" for k, v in payload["args"].items())[:140], 6000)
        elif name == "activity":
            self.activity_lbl.setText(f"\u25b8 {payload}")
        elif name == "screen_note":
            self.activity_lbl.setText(f"\u25b8 {payload}")
        elif name == "memories" and payload:
            self._ticker_items = [f"Recalled: {m}" for m in payload] + self._ticker_items[:6]
            self._ticker_i = 0
            self._rotate_ticker()
        elif name == "memory_learned":
            verb = "Updated" if payload.get("replaced") else "Learned"
            self._ticker_items.insert(0, f"{verb}: {payload['fact']}")
            self._ticker_items = self._ticker_items[:10]
            self._ticker_i = 0
            self._rotate_ticker()
        elif name in {"hint", "toast"}:
            self._show_hint(str(payload), 9000)
        elif name == "camera_state" and payload in ("unavailable", "recovered"):
            msg = (
                "Camera not found or busy (another app may be using it). Voice and screen still work; retrying every 5 s."
                if payload == "unavailable" else "Camera reconnected \u2013 I can see you again."
            )
            self._show_hint(msg, 8000)
            if not self.isVisible():
                self.tray.showMessage("Buddy", msg, QSystemTrayIcon.MessageIcon.Information, 5000)

    def _show_hint(self, text: str, ms: int) -> None:
        self.hint.setText(text)
        self.hint.show()
        self._hint_timer.start(ms)

    def _refresh_video_jobs(self) -> None:
        from local_video import ACTIVE_VIDEO_STATES, job_path, request_stop, video_job_rows

        rows = video_job_rows()
        if rows == self._video_rows:
            return
        self._video_rows = rows
        while self.video_jobs.count():
            self.video_jobs.takeAt(0).widget().deleteLater()
        for item in rows:
            widget = QWidget()
            row = QHBoxLayout(widget)
            row.setContentsMargins(0, 0, 0, 0)
            stage = "Stopping…" if item["stopping"] and item["state"] in ACTIVE_VIDEO_STATES else item["state"].replace("_", " ").capitalize()
            if item.get("shot") and item.get("shots"):
                stage += f" · shot {item['shot']} of {item['shots']}"
            label = QLabel(f"Video {item['job_id'][:8]} · {stage}")
            label.setWordWrap(True)
            label.setToolTip(item.get("error", item.get("output", item["job_id"])))
            row.addWidget(label, 1)
            if item["state"] in ACTIVE_VIDEO_STATES:
                stop = QPushButton("Stop video")
                stop.setEnabled(not item["stopping"])
                stop.clicked.connect(lambda _, jid=item["job_id"]: request_stop(job_path(jid)))
                row.addWidget(stop)
            self.video_jobs.addWidget(widget)
        QTimer.singleShot(0, self._reanchor)

    def _rotate_ticker(self) -> None:
        if not self._ticker_items:
            return
        self.ticker.setText(self._ticker_items[self._ticker_i % len(self._ticker_items)])
        self._ticker_i += 1

    def _update_preview(self) -> None:
        if settings.preview == "off" or settings.hud_collapsed or not self.isVisible() or not self.jarvis:
            return
        p = self.jarvis.perception
        if settings.preview == "camera":
            frame = p.camera.latest()
            if frame is None:
                self.preview.setText("Camera off" if not settings.camera_enabled else "Waiting for camera...")
                return
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        else:
            rgb = p.screen.thumbnail
            if rgb is None:
                self.preview.setText("Screen awareness off" if not settings.screen_enabled else "Waiting for screen...")
                return
        h, w, _ = rgb.shape
        img = QImage(rgb.data, w, h, 3 * w, QImage.Format.Format_RGB888).copy()
        self.preview.setPixmap(
            QPixmap.fromImage(img).scaled(self.preview.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        )


INSTANCE_NAME = "BuddyAI-JARVIS"


def ensure_ollama() -> None:
    try:
        import auto_runtime

        ok, actions = auto_runtime.ensure_ollama_healthy()
        for act in actions:
            log.info("self-heal: %s", act)
        if not ok:
            log.warning("Ollama did not start automatically; Buddy will retry when needed")
    except Exception as e:
        log.warning("could not start Ollama: %s", e)


def keep_running_after_errors() -> None:
    """Log an unhandled error and say so. Without this, Qt closes the whole program and leaves no trace."""
    def hook(kind, value, tb) -> None:
        if issubclass(kind, KeyboardInterrupt):
            sys.__excepthook__(kind, value, tb)
            return
        log.error("unhandled error", exc_info=(kind, value, tb))
        try:
            bus.emit("toast", f"Something went wrong ({kind.__name__}). Buddy is still running. Details are in logs\\jarvis.log.")
        except Exception:
            pass

    sys.excepthook = hook
    threading.excepthook = lambda a: hook(a.exc_type, a.exc_value, a.exc_traceback) if a.exc_type is not SystemExit else None


def main() -> int:
    setup_logging()
    keep_running_after_errors()
    import net_policy

    net_policy.install()      # before anything can open a connection
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    want_workspace = "--workspace" in sys.argv

    from PyQt6.QtNetwork import QLocalServer, QLocalSocket

    probe = QLocalSocket()
    probe.connectToServer(INSTANCE_NAME)
    if probe.waitForConnected(300):  # already running: ask that instance to show itself
        probe.write(b"workspace" if want_workspace else b"hud")
        probe.flush()
        probe.waitForBytesWritten(300)
        return 0
    ensure_ollama()

    global ICON_FONT
    families = set(QFontDatabase.families())
    if ICON_FONT not in families:
        ICON_FONT = "Segoe MDL2 Assets"
    hud = Hud(app)
    start_hotkeys(hud.bridge)
    if settings.hud_visible:
        hud.show()
        hud._reanchor()

    from brain import Jarvis  # heavy imports after the window is up

    jarvis = Jarvis()
    hud.jarvis = jarvis
    jarvis.start()

    def on_instance_message() -> None:
        conn = server.nextPendingConnection()
        if conn is None:
            return
        conn.waitForReadyRead(300)
        if bytes(conn.readAll()) == b"workspace":
            hud.open_workspace_window()
        else:
            hud.show()
            hud.raise_()
        conn.disconnectFromServer()

    server = QLocalServer(app)
    QLocalServer.removeServer(INSTANCE_NAME)
    server.listen(INSTANCE_NAME)
    server.newConnection.connect(on_instance_message)
    if want_workspace:
        hud.open_workspace_window()
    log.info("HUD up; booting models in the background")
    code = app.exec()
    jarvis.shutdown()
    time.sleep(0.2)
    return code


if __name__ == "__main__":
    sys.exit(main())
