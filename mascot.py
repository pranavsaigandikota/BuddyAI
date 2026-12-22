"""Animated geometric bot creatures: 9 polygon/circle families, 2 dot eyes following the mouse, and color mixes.

Idle, a creature tracks the mouse cursor with its 2 dot eyes and blinks naturally.
Working, its body bounces/sways/pulses and glows while its eyes dart around.
"""
from __future__ import annotations

import math
import time
import weakref

from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer
from PyQt6.QtGui import QColor, QCursor, QPainter, QPainterPath, QPen, QPixmap, QPolygonF, QRadialGradient
from PyQt6.QtWidgets import QWidget

PAGE = QColor("#0A0A0A")
WORKING: set[str] = set()  # identities whose characters animate as working

VIEW = 120.0
EYE_R = 4.6
EYE_CX = 11.5
EYE_CY = -4.0
FAMILIES = 9

# Curated multi-color mixes: (name, primary, secondary, outline/detail)
COLOR_MIXES: list[tuple[str, str, str, str]] = [
    ("Lavender Dusk", "#B5A3D1", "#E28A8A", "#6D6287"),
    ("Electric Gold", "#FFE45E", "#FFF099", "#231B15"),
    ("Forest Origami", "#6EC071", "#2D8A3E", "#1E5E2A"),
    ("Honeycomb", "#FFD43B", "#F59E42", "#D8E2EA"),
    ("Wool & Oak", "#9E7647", "#6E5239", "#E5C185"),
    ("Crystal Glacier", "#5C83D6", "#F7F39A", "#4A4E54"),
    ("Frost Dome", "#D8E5F0", "#9BD6FA", "#53CBEB"),
    ("Crimson Wing", "#E62E5C", "#423B40", "#1F1B1E"),
    ("Ember Pot", "#8C1C13", "#FFC845", "#1E1E1E"),
    ("Neon Mint", "#34D399", "#1E293B", "#A7F3D0"),
]


def identity_seed(identity: str) -> int:
    h = 0
    for ch in identity:
        h = ((h << 5) - h + ord(ch)) & 0xFFFFFFFF
    if h >= 2**31:
        h -= 2**32
    return abs(h)


def resolve_color_mix(color_spec: str, seed: int = 0) -> tuple[QColor, QColor, QColor]:
    """Resolve a hex color, mix name, or 'primary|secondary|outline' string into 3 QColors."""
    spec = (color_spec or "").strip()
    if "|" in spec:
        parts = [p.strip() for p in spec.split("|") if p.strip()]
        c1 = QColor(parts[0])
        c2 = QColor(parts[1]) if len(parts) > 1 else c1.lighter(130)
        c3 = QColor(parts[2]) if len(parts) > 2 else c1.darker(150)
        return c1, c2, c3
    for name, p, s, o in COLOR_MIXES:
        if spec.lower() == name.lower():
            return QColor(p), QColor(s), QColor(o)
    base = QColor(spec) if spec.startswith("#") else QColor(COLOR_MIXES[seed % len(COLOR_MIXES)][1])
    if not base.isValid():
        base = QColor("#60A5FA")
    h, s, v, _ = base.getHsv()
    sec = QColor.fromHsv((h + 38) % 360, max(40, min(255, int(s * 0.85))), min(255, int(v * 1.15)))
    out = QColor.fromHsv((h + 180) % 360 if s < 60 else h, min(255, int(s * 1.1)), max(35, int(v * 0.45)))
    return base, sec, out


def _poly(pts: list[tuple[float, float]]) -> QPolygonF:
    return QPolygonF([QPointF(x, y) for x, y in pts])


def _reg_poly(cx: float, cy: float, r: float, sides: int, rot_deg: float = 0.0) -> QPolygonF:
    pts = []
    for i in range(sides):
        a = math.radians(rot_deg + i * (360.0 / sides))
        pts.append((cx + math.cos(a) * r, cy + math.sin(a) * r))
    return _poly(pts)


def _kf(frames, t: float) -> tuple[float, ...]:
    for (p0, v0), (p1, v1) in zip(frames, frames[1:]):
        if p0 <= t <= p1:
            u = (t - p0) / (p1 - p0) if p1 > p0 else 0.0
            u = 0.5 - 0.5 * math.cos(math.pi * u)
            return tuple(a + (b - a) * u for a, b in zip(v0, v1))
    return frames[-1][1]


def _loop(*frames):
    return list(frames) + [(1.0, frames[0][1])]


_FLOAT = (1.8, _loop((0, (0, 2, 1.02, 1, 0)), (0.5, (0, -3, 0.98, 1, 0))))
_STRETCH = (1.35, _loop((0, (0, 2, 1.04, 0.96, 0)), (0.5, (0, -3, 0.96, 1.05, 0))))
_SWAY = (1.6, _loop((0, (-1, 0, 1, 1, -3)), (0.5, (1, 0, 1, 1, 3))))
_TURN = (2.4, _loop((0, (0, 0, 0.98, 0.98, -4)), (0.5, (0, 0, 1.04, 1.04, 4))))
_SQUASH = (1.35, _loop((0, (0, 0, 1.04, 0.96, 0)), (0.5, (0, 0, 0.96, 1.04, 0))))
_PULSE = (1.1, _loop((0, (0, 0, 0.96, 0.96, 0)), (0.45, (0, 0, 1.06, 1.06, 0))))
_RING = (1.35, _loop((0, (0, 0, 1, 1, -4)), (0.35, (0, 0, 1, 1, 5)), (0.65, (0, 0, 1, 1, -3))))
BODY_MOTION = {0: _FLOAT, 1: _STRETCH, 2: _SWAY, 3: _FLOAT, 4: _SQUASH, 5: _TURN, 6: _FLOAT, 7: _PULSE, 8: _RING}

EYE_LOOPS = [
    (6.6, 0.0, _loop((0, (-9, 1, 1, 0.94)), (0.18, (9, -2, 1, 1.04)), (0.34, (0, -8, 1.08, 1.08)),
                     (0.48, (0, 0, 1.12, 0.82)), (0.51, (0, 0, 1.05, 0.08)), (0.54, (0, 0, 1.12, 0.9)),
                     (0.72, (-5, 7, 1, 0.9)), (0.86, (7, 3, 1, 1)))),
    (7.2, 1.4, _loop((0, (0, -8, 1.06, 1.06)), (0.16, (8, 2, 1, 1)), (0.31, (0, 8, 1, 0.9)), (0.46, (-8, 2, 1, 1)),
                     (0.61, (0, 0, 0.88, 1.1)), (0.76, (0, -7, 1, 1.08)), (0.88, (0, 6, 1.08, 0.86)))),
    (6.1, 3.2, _loop((0, (0, 0, 0.9, 1.08)), (0.2, (0, 0, 1.14, 0.84)), (0.24, (0, 0, 1.08, 0.08)),
                     (0.28, (0, 0, 1.02, 1.02)), (0.45, (-9, -3, 1, 0.94)), (0.62, (9, 2, 1, 1.05)),
                     (0.8, (0, -8, 1.06, 1.06)))),
    (7.8, 2.1, _loop((0, (0, 7, 1, 0.9)), (0.14, (0, -9, 1, 1.08)), (0.3, (8, -2, 1, 1)), (0.47, (-8, 3, 1, 0.94)),
                     (0.63, (0, 0, 1.12, 0.82)), (0.78, (0, -7, 0.9, 1.08)), (0.91, (0, 5, 1.06, 0.9)))),
]


def _luminance(c: QColor) -> float:
    def ch(v: float) -> float:
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    return 0.2126 * ch(c.redF()) + 0.7152 * ch(c.greenF()) + 0.0722 * ch(c.blueF())


def contrast(a: QColor, b: QColor) -> float:
    la, lb = _luminance(a), _luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def eye_color(body: QColor) -> QColor:
    return QColor("#F8FAFC") if contrast(body, QColor("#111111")) < 2.2 else QColor("#111111")


def bubble_color(hex_color: str) -> str:
    """The bot's primary hue, darkened until white text on it reads comfortably."""
    base, _, _ = resolve_color_mix(hex_color)
    for k in range(21):
        f = 1 - k * 0.04
        c = QColor(int(base.red() * f), int(base.green() * f), int(base.blue() * f))
        if contrast(c, QColor("#FFFFFF")) >= 4.5:
            return c.name()
    return "#2A2A2A"


def blink_scale(seed: int, now: float) -> float:
    """Vertical eye scale for an idle character: 1.0 open, smaller mid-blink."""
    t = (now + (seed % 997) / 997 * 5.0) % (3.4 + (seed % 30) / 10)
    return max(0.08, abs(t - 0.07) / 0.07) if t < 0.14 else 1.0


def _draw_creature(p: QPainter, family: int, c1: QColor, c2: QColor, c3: QColor) -> tuple[float, float]:
    """Draw one of the 9 geometric creature silhouettes and return its (eye_center_x, eye_center_y)."""
    p.setPen(Qt.PenStyle.NoPen)

    if family == 0:
        # Twin Octagons
        p.setPen(QPen(c3, 3.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(c1)
        p.drawPolygon(_reg_poly(26, -14, 18, 8, 22.5))
        p.drawPolygon(_reg_poly(-12, 6, 30, 8, 22.5))
        p.setBrush(c2)
        p.drawPolygon(_poly([(-26, 18), (-12, 13), (2, 18), (-12, 21)]))
        return -12.0, 2.0

    if family == 1:
        # Spark Ears (circle + 2 diamond ears)
        p.setPen(QPen(c3, 4.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(c1)
        p.drawPolygon(_poly([(-38, -42), (-14, -30), (-16, -8), (-34, -14)]))
        p.drawPolygon(_poly([(38, -42), (14, -30), (16, -8), (34, -14)]))
        p.drawEllipse(QPointF(0, 12), 26, 26)
        return 0.0, 10.0

    if family == 2:
        # Origami Bird
        p.setBrush(c2)
        p.drawPolygon(_poly([(-14, -38), (18, -28), (48, -2), (14, -22)]))
        p.setBrush(c1)
        p.drawPolygon(_poly([(-16, -42), (-4, -30), (-18, -16), (-28, -26)]))
        p.drawPolygon(_poly([(-14, -26), (-2, -26), (12, 42), (-16, 44)]))
        return -12.0, -28.0

    if family == 3:
        # Hex Bee (wings + bordered hexagon + antenna)
        p.setBrush(c3)
        p.drawRoundedRect(QRectF(-48, -20, 34, 15), 7.5, 7.5)
        p.drawRoundedRect(QRectF(14, -20, 34, 15), 7.5, 7.5)
        p.setPen(QPen(c2, 5.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(c1)
        p.drawPolygon(_reg_poly(0, 8, 30, 6, 30.0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#1F2937"))
        p.drawPolygon(_poly([(-16, -34), (-11, -34), (-4, -16), (-9, -14)]))
        return 0.0, 6.0

    if family == 4:
        # Fluffy Ram (horns + pentagon body + scalloped cloud head)
        p.setBrush(c3)
        p.drawPolygon(_poly([(-44, -6), (-20, -14), (-18, -4), (-38, 0)]))
        p.drawPolygon(_poly([(44, -6), (20, -14), (18, -4), (38, 0)]))
        p.setBrush(c1)
        p.drawPolygon(_poly([(-18, -24), (24, -32), (38, 0), (26, 36), (-18, 36)]))
        p.setBrush(c2)
        cloud = QPainterPath()
        for i in range(14):
            a = i / 14 * math.pi * 2
            cloud.addEllipse(QPointF(-6 + math.cos(a) * 18, -4 + math.sin(a) * 17), 9, 9)
        cloud.addEllipse(QPointF(-6, -4), 19, 18)
        p.drawPath(cloud)
        return -6.0, -4.0

    if family == 5:
        # Crystal Antler
        p.setBrush(c3)
        p.drawPolygon(_poly([(-26, 18), (0, 12), (26, 22), (16, 42), (-20, 42)]))
        p.setBrush(c1)
        p.drawPolygon(_poly([(0, -10), (24, 34), (0, 26), (-24, 34)]))
        p.setBrush(c2)
        p.drawPolygon(_poly([(0, -6), (-32, -38), (-16, -32), (0, -14), (16, -32), (32, -38)]))
        return 0.0, 12.0

    if family == 6:
        # Frost Dome
        p.setBrush(c1)
        p.drawRoundedRect(QRectF(-28, -14, 52, 54), 18, 18)
        p.setBrush(c2)
        p.drawChord(QRectF(-24, -40, 48, 42), 0, 180 * 16)
        p.setBrush(c3)
        p.drawRoundedRect(QRectF(-34, -22, 68, 7), 3.5, 3.5)
        return 0.0, 6.0

    if family == 7:
        # Winged Orb
        p.setBrush(c2)
        p.drawPolygon(_poly([(-12, -38), (-42, -4), (-38, 44), (-22, 12)]))
        p.drawPolygon(_poly([(10, -28), (44, 0), (32, 32), (16, 4)]))
        p.setBrush(c1)
        p.drawEllipse(QPointF(0, 4), 24, 24)
        return 0.0, 4.0

    # family == 8: Flame Pot
    p.setBrush(c2)
    p.drawPolygon(_poly([(-4, -10), (-6, -42), (6, -32), (4, -10)]))
    p.setBrush(c1)
    p.drawPolygon(_poly([(-22, 0), (0, -14), (22, 0), (16, 36), (-16, 36)]))
    p.setBrush(c3)
    p.drawRoundedRect(QRectF(-40, -6, 80, 6.5), 3.2, 3.2)
    return 0.0, 12.0


def paint_mascot(p: QPainter, rect: QRectF, identity: str, color: str, working: bool,
                 now: float | None = None, gaze: tuple[float, float] = (0.0, 0.0), happy: bool = False) -> None:
    now = time.monotonic() if now is None else now
    seed = identity_seed(identity or "agent")
    family = seed % FAMILIES
    c1, c2, c3 = resolve_color_mix(color, seed)
    unit = rect.width() / VIEW
    p.save()
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.translate(rect.center())
    p.scale(unit, unit)
    p.setPen(Qt.PenStyle.NoPen)
    phase_s = (seed % 997) / 997 * 5.0

    if working:
        glow = QRadialGradient(QPointF(0, 0), 62)
        g = QColor(c1)
        g.setAlpha(120)
        glow.setColorAt(0.55, g)
        g.setAlpha(0)
        glow.setColorAt(1.0, g)
        p.setBrush(glow)
        p.drawEllipse(QPointF(0, 0), 62, 62)
        dur, frames = BODY_MOTION[family]
        tx, ty, sx, sy, rot = _kf(frames, ((now + phase_s) % dur) / dur)
    else:
        tx, ty, sx, sy, rot = gaze[0] * 1.8, gaze[1] * 1.8, 1.0, 1.0, 0.0

    p.save()
    p.translate(tx, ty)
    p.rotate((now * 65.0) % 360 if working else rot)
    p.scale(0.72 if working else sx, 0.72 if working else sy)
    ecx, ecy = _draw_creature(p, family, c1, c2, c3)

    # Eyes share the creature transform so they rotate with its face.
    p.save()
    if working:
        dur, delay, frames = EYE_LOOPS[seed % 4]
        ex, ey, esx, esy = _kf(frames, ((now + delay + phase_s) % dur) / dur)
        ex, ey = ex / 100 * VIEW * 0.4, ey / 100 * VIEW * 0.4
    else:
        ex, ey, esx, esy = gaze[0] * 7.5, gaze[1] * 6.5, 1.0, blink_scale(seed, now)

    p.translate(ecx + ex, ecy + ey)
    p.scale(esx, esy)
    ec = eye_color(c1)
    if happy:
        pen = QPen(ec, 3.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        for cx in (-EYE_CX, EYE_CX):
            p.drawLine(QPointF(cx - 4, 2), QPointF(cx, -2))
            p.drawLine(QPointF(cx, -2), QPointF(cx + 4, 2))
    else:
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(ec)
        for cx in (-EYE_CX, EYE_CX):
            p.drawEllipse(QPointF(cx, 0.0), EYE_R, EYE_R)
    p.restore()
    p.restore()
    p.restore()


def mascot_pixmap(identity: str, color: str, size: int) -> QPixmap:
    pm = QPixmap(size * 2, size * 2)
    pm.setDevicePixelRatio(2)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    paint_mascot(p, QRectF(0, 0, size, size), identity, color, False, now=0.5)
    p.end()
    return pm


_live: "weakref.WeakSet[QWidget]" = weakref.WeakSet()
_timer: QTimer | None = None


def _tick() -> None:
    """Repaint only characters on screen that changed: working, following the pointer, or blinking."""
    cursor = QCursor.pos()
    now = time.monotonic()
    for w in list(_live):
        try:
            if not w.isVisible() or w.window().isMinimized() or w.visibleRegion().isEmpty():
                continue
            if w._advance(cursor, now):
                w.update()
        except RuntimeError:
            _live.discard(w)


def _register(w: QWidget) -> None:
    global _timer
    _live.add(w)
    if _timer is None:
        _timer = QTimer()
        _timer.setInterval(33)
        _timer.timeout.connect(_tick)
        _timer.start()


class Mascot(QWidget):
    """A live geometric creature for one bot with 2 dot eyes tracking the cursor."""

    def __init__(self, identity: str, color: str, size: int = 28, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.identity = identity
        self.body_color = color
        self.force_working = False
        self._gaze = [0.0, 0.0]
        self._animating = False
        self._hovered = False
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        _register(self)

    def set_identity(self, identity: str, color: str) -> None:
        self.identity, self.body_color = identity, color
        self.update()

    @property
    def working(self) -> bool:
        return self.force_working or self.identity in WORKING

    def _advance(self, cursor, now: float) -> bool:
        center = self.mapToGlobal(self.rect().center())
        dx, dy = cursor.x() - center.x(), cursor.y() - center.y()
        dist = math.hypot(dx, dy) or 1.0
        reach = min(1.0, dist / 260)
        tx, ty = dx / dist * reach, dy / dist * reach
        step_x, step_y = (tx - self._gaze[0]) * 0.18, (ty - self._gaze[1]) * 0.18
        self._gaze[0] += step_x
        self._gaze[1] += step_y
        animating = self.working or blink_scale(identity_seed(self.identity or "agent"), now) < 1.0
        hovered = self.rect().contains(self.mapFromGlobal(cursor))
        hover_changed = hovered != self._hovered
        self._hovered = hovered
        changed = animating or self._animating or hover_changed or abs(step_x) + abs(step_y) > 0.002
        self._animating = animating
        return changed

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        paint_mascot(p, QRectF(self.rect()), self.identity, self.body_color, self.working, gaze=tuple(self._gaze), happy=self._hovered)
        p.end()


class GroupMascot(QWidget):
    """Two or three member creatures huddled together."""

    def __init__(self, members: list[tuple[str, str]], size: int = 28, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.members = members
        self._animating = False
        self._hovered = False
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        _register(self)

    def set_members(self, members: list[tuple[str, str]]) -> None:
        self.members = members
        self.update()

    def _advance(self, cursor, _now: float) -> bool:
        animating = any(ident in WORKING for ident, _ in self.members[:3])
        hovered = self.rect().contains(self.mapFromGlobal(cursor))
        changed = animating or self._animating or hovered != self._hovered
        self._hovered, self._animating = hovered, animating
        return changed

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        s = float(self.width())
        members = self.members[:3]
        if not members:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(245, 245, 245, 30))
            p.drawEllipse(QRectF(s * 0.1, s * 0.1, s * 0.8, s * 0.8))
        elif len(members) == 1:
            paint_mascot(p, QRectF(0, 0, s, s), members[0][0], members[0][1], members[0][0] in WORKING, happy=self._hovered)
        elif len(members) == 2:
            for (ident, col), (x, y) in zip(members, ((0, 0), (s * 0.4, s * 0.4))):
                paint_mascot(p, QRectF(x, y, s * 0.6, s * 0.6), ident, col, ident in WORKING, happy=self._hovered)
        else:
            spots = ((s * 0.2, 0), (0, s * 0.45), (s * 0.45, s * 0.45))
            for (ident, col), (x, y) in zip(members, spots):
                paint_mascot(p, QRectF(x, y, s * 0.56, s * 0.56), ident, col, ident in WORKING, happy=self._hovered)
        p.end()
