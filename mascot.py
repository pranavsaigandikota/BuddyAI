"""Animated bot characters: organic bodies with bar eyes.

Idle, a character follows the pointer and blinks. Working, its body bounces, sways or squashes
(by body family), morphs slightly and glows, while its eyes dart around. One shared timer drives
every visible character so many on screen stay cheap.
"""
from __future__ import annotations

import math
import time
import weakref

from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer
from PyQt6.QtGui import QColor, QCursor, QPainter, QPainterPath, QPixmap, QRadialGradient
from PyQt6.QtWidgets import QWidget

PAGE = QColor("#0A0A0A")
WORKING: set[str] = set()  # identities whose characters animate as working

VIEW = 120.0
EYE_W, EYE_H, EYE_CX = 7.0, 24.0, 10.5
FAMILIES = 10


def identity_seed(identity: str) -> int:
    h = 0
    for ch in identity:
        h = ((h << 5) - h + ord(ch)) & 0xFFFFFFFF
    if h >= 2**31:
        h -= 2**32
    return abs(h)


def _ring(n: int, radius) -> list[tuple[float, float]]:
    out = []
    for i in range(n):
        a = i / n * math.pi * 2
        r = radius(a)
        out.append((math.cos(a) * r, math.sin(a) * r))
    return out


def _squircle() -> list[tuple[float, float]]:
    out = []
    for i in range(32):
        a = i / 32 * math.pi * 2
        x, y = math.cos(a), math.sin(a)
        out.append((math.copysign(math.sqrt(abs(x)), x) * 46, math.copysign(math.sqrt(abs(y)), y) * 43))
    return out


TEMPLATES: list[list[tuple[float, float]]] = [
    [(-43, 22), (-51, 16), (-53, 6), (-49, -4), (-40, -12), (-30, -13), (-27, -24), (-18, -34), (-6, -36), (4, -32),
     (12, -42), (25, -45), (37, -38), (43, -27), (42, -17), (51, -11), (56, 0), (54, 12), (46, 20), (30, 24), (0, 25),
     (-29, 25)],
    [(0, -52), (12, -35), (28, -17), (39, 2), (42, 21), (34, 38), (19, 49), (0, 52), (-19, 49), (-34, 38), (-42, 21),
     (-39, 2), (-28, -17), (-12, -35)],
    [(-42, -23), (-27, -40), (-7, -46), (14, -40), (33, -27), (46, -8), (46, 14), (35, 34), (14, 46), (-8, 46),
     (-29, 38), (-43, 21), (-48, 0)],
    _ring(40, lambda a: 44 + math.cos(a * 5) * 5),
    _ring(36, lambda a: 43 + math.cos(a * 6) * 7),
    _squircle(),
    [(0, 48), (-14, 36), (-32, 20), (-45, 0), (-43, -20), (-29, -36), (-10, -39), (0, -27), (10, -39), (29, -36),
     (43, -20), (45, 0), (32, 20), (14, 36)],
    [(-48, 35), (-38, 22), (-34, -8), (-27, -31), (-12, -44), (0, -48), (12, -44), (27, -31), (34, -8), (38, 22),
     (48, 35), (26, 42), (0, 44), (-26, 42)],
    [(-45, -19), (-28, -38), (-4, -46), (22, -41), (42, -25), (49, -2), (42, 23), (22, 42), (-4, 47), (-29, 38),
     (-46, 18), (-50, 0)],
    [(-50, 0), (-45, -20), (-30, -38), (0, -48), (30, -38), (45, -20), (50, 0), (35, 10), (18, 12), (16, 38), (0, 46),
     (-16, 38), (-18, 12), (-35, 10)],
]

_points_cache: dict[tuple[int, float], list[tuple[float, float]]] = {}


def body_points(seed: int, phase_offset: float = 0.0) -> list[tuple[float, float]]:
    key = (seed, phase_offset)
    if key in _points_cache:
        return _points_cache[key]
    phase = (seed % 360) * math.pi / 180 + phase_offset
    family = seed % FAMILIES
    xs = 1 + math.sin(phase) * 0.035
    ys = 1 + math.cos(phase) * 0.025
    shear = math.sin(phase * 1.7) * 0.025
    pts = [(x * xs + y * shear, y * ys) for x, y in TEMPLATES[family]]
    for _ in range(1 if 3 <= family <= 5 else 2):
        nxt = []
        for i, (x, y) in enumerate(pts):
            x2, y2 = pts[(i + 1) % len(pts)]
            nxt.append((x * 0.75 + x2 * 0.25, y * 0.75 + y2 * 0.25))
            nxt.append((x * 0.25 + x2 * 0.75, y * 0.25 + y2 * 0.75))
        pts = nxt
    _points_cache[key] = pts
    return pts


def smooth_path(pts: list[tuple[float, float]]) -> QPainterPath:
    n = len(pts)
    path = QPainterPath(QPointF(*pts[0]))
    for i in range(n):
        bx, by = pts[(i - 1) % n]
        cx, cy = pts[i]
        nx, ny = pts[(i + 1) % n]
        ax, ay = pts[(i + 2) % n]
        path.cubicTo(cx + (nx - bx) / 6, cy + (ny - by) / 6, nx - (ax - cx) / 6, ny - (ay - cy) / 6, nx, ny)
    path.closeSubpath()
    return path


def _kf(frames, t: float) -> tuple[float, ...]:
    for (p0, v0), (p1, v1) in zip(frames, frames[1:]):
        if p0 <= t <= p1:
            u = (t - p0) / (p1 - p0) if p1 > p0 else 0.0
            u = 0.5 - 0.5 * math.cos(math.pi * u)
            return tuple(a + (b - a) * u for a, b in zip(v0, v1))
    return frames[-1][1]


def _loop(*frames):
    return list(frames) + [(1.0, frames[0][1])]


# body: (tx, ty, sx, sy, rotation°)
_FLOAT = (1.8, _loop((0, (0, 2, 1.02, 1, 0)), (0.5, (0, -3, 0.98, 1, 0))))
_STRETCH = (1.35, _loop((0, (0, 2, 1.04, 0.96, 0)), (0.5, (0, -3, 0.96, 1.05, 0))))
_SWAY = (1.6, _loop((0, (-1, 0, 1, 1, -3)), (0.5, (1, 0, 1, 1, 3))))
_TURN = (2.4, _loop((0, (0, 0, 0.98, 0.98, -4)), (0.5, (0, 0, 1.04, 1.04, 4))))
_SQUASH = (1.35, _loop((0, (0, 0, 1.04, 0.96, 0)), (0.5, (0, 0, 0.96, 1.04, 0))))
_PULSE = (1.1, _loop((0, (0, 0, 0.96, 0.96, 0)), (0.45, (0, 0, 1.06, 1.06, 0))))
_RING = (1.35, _loop((0, (0, 0, 1, 1, -4)), (0.35, (0, 0, 1, 1, 5)), (0.65, (0, 0, 1, 1, -3))))
BODY_MOTION = {0: _FLOAT, 1: _STRETCH, 2: _SWAY, 8: _SWAY, 3: _TURN, 4: _TURN, 5: _SQUASH, 9: _SQUASH, 6: _PULSE, 7: _RING}

# eyes: (tx %, ty %, sx, sy), duration, delay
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
    return QColor("#F5F5F5") if contrast(body, QColor("#000000")) < 2 else PAGE


def bubble_color(hex_color: str) -> str:
    """The bot's hue, darkened until white text on it reads comfortably."""
    base = QColor(hex_color)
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


def paint_mascot(p: QPainter, rect: QRectF, identity: str, color: str, working: bool,
                 now: float | None = None, gaze: tuple[float, float] = (0.0, 0.0)) -> None:
    now = time.monotonic() if now is None else now
    seed = identity_seed(identity or "agent")
    family = seed % FAMILIES
    body = QColor(color)
    unit = rect.width() / VIEW
    p.save()
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.translate(rect.center())
    p.scale(unit, unit)
    p.setPen(Qt.PenStyle.NoPen)
    phase_s = (seed % 997) / 997 * 5.0

    if working:
        glow = QRadialGradient(QPointF(0, 0), 62)
        g = QColor(body)
        g.setAlpha(120)
        glow.setColorAt(0.55, g)
        g.setAlpha(0)
        glow.setColorAt(1.0, g)
        p.setBrush(glow)
        p.drawEllipse(QPointF(0, 0), 62, 62)
        morph_ms = 4800 + (seed % 24) * 100
        m = 0.5 - 0.5 * math.cos(2 * math.pi * (((now + phase_s) * 1000) % morph_ms) / morph_ms)
        a, b = body_points(seed), body_points(seed, 0.42)
        pts = [(x1 + (x2 - x1) * m, y1 + (y2 - y1) * m) for (x1, y1), (x2, y2) in zip(a, b)]
        dur, frames = BODY_MOTION[family]
        tx, ty, sx, sy, rot = _kf(frames, ((now + phase_s) % dur) / dur)
    else:
        pts = body_points(seed)
        tx, ty, sx, sy, rot = gaze[0] * 2, gaze[1] * 2, 1, 1, 0
    path = smooth_path(pts)

    if not working:
        p.save()
        p.translate(tx, ty + 2.5)
        p.setBrush(QColor(0, 0, 0, 90))
        p.drawPath(path)
        p.restore()
    p.save()
    p.translate(tx, ty)
    p.rotate(rot)
    p.scale(sx, sy)
    p.setBrush(body)
    p.drawPath(path)
    p.restore()

    p.save()
    if working:
        dur, delay, frames = EYE_LOOPS[seed % 4]
        ex, ey, esx, esy = _kf(frames, ((now + delay + phase_s) % dur) / dur)
        ex, ey = ex / 100 * VIEW * 0.5, ey / 100 * VIEW * 0.5
    else:
        ex, ey, esx, esy = gaze[0] * 7, gaze[1] * 6, 1.0, blink_scale(seed, now)
    p.translate(ex, ey)
    p.rotate((seed % 9) - 4)
    p.scale(esx, esy)
    p.setBrush(eye_color(body))
    for cx in (-EYE_CX, EYE_CX):
        p.drawRoundedRect(QRectF(cx - EYE_W / 2, -EYE_H / 2, EYE_W, EYE_H), EYE_W / 2, EYE_W / 2)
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
    """A live character for one bot. Working state comes from ``WORKING`` or ``force_working``."""

    def __init__(self, identity: str, color: str, size: int = 28, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.identity = identity
        self.body_color = color
        self.force_working = False
        self._gaze = [0.0, 0.0]
        self._animating = False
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
        changed = animating or self._animating or abs(step_x) + abs(step_y) > 0.002
        self._animating = animating
        return changed

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        paint_mascot(p, QRectF(self.rect()), self.identity, self.body_color, self.working, gaze=tuple(self._gaze))
        p.end()


class GroupMascot(QWidget):
    """Two or three member characters huddled together."""

    def __init__(self, members: list[tuple[str, str]], size: int = 28, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.members = members
        self._animating = False
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        _register(self)

    def set_members(self, members: list[tuple[str, str]]) -> None:
        self.members = members
        self.update()

    def _advance(self, _cursor, _now: float) -> bool:
        animating = any(ident in WORKING for ident, _ in self.members[:3])
        changed, self._animating = animating or self._animating, animating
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
            paint_mascot(p, QRectF(0, 0, s, s), members[0][0], members[0][1], members[0][0] in WORKING)
        elif len(members) == 2:
            for (ident, col), (x, y) in zip(members, ((0, 0), (s * 0.4, s * 0.4))):
                paint_mascot(p, QRectF(x, y, s * 0.6, s * 0.6), ident, col, ident in WORKING)
        else:
            spots = ((s * 0.2, 0), (0, s * 0.45), (s * 0.45, s * 0.45))
            for (ident, col), (x, y) in zip(members, spots):
                paint_mascot(p, QRectF(x, y, s * 0.56, s * 0.56), ident, col, ident in WORKING)
        p.end()
