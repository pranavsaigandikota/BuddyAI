"""Govee bulb as JARVIS's status light, synced to the voice.

Backends, tried in order:
1. LAN (UDP 4001/4002/4003, needs "LAN Control" on in the Govee app) - fast enough for sound sync.
2. Govee cloud API (key in GOVEE_API_KEY or data/light.json "api_key") - status colours only, no sound sync.
3. Nothing reachable: an on-screen edge glow (``light_frame`` events, drawn by the HUD) takes its place,
   and the bulb is retried every minute.

When JARVIS goes back to idle the bulb returns to whatever it showed before (or follows the screen
if "ambient screen sync" is on).
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import socket
import threading
import time
import uuid
from pathlib import Path

import httpx

from core import Status, bus, settings

log = logging.getLogger("jarvis.light")

CONFIG = Path(__file__).with_name("data") / "light.json"
LEGACY = Path.home() / "Documents" / "ChatGPT" / "Pranav" / "govee-screen-sync" / "settings.json"
GROUP = ("239.255.255.250", 4001)
CLOUD = "https://openapi.api.govee.com/router/api/v1"

FPS = 10
STATE_RGB = {  # same colours as the tray orb
    Status.LISTENING: (54, 224, 122),
    Status.TRANSCRIBING: (230, 200, 74),
    Status.THINKING: (143, 124, 255),
    Status.ACTING: (255, 159, 67),
    Status.SPEAKING: (76, 201, 255),
    Status.ERROR: (255, 92, 92),
}
AGENT_RGB = (255, 159, 67)  # background agent team at work while JARVIS is otherwise idle
WAKE_RGB = (200, 245, 255)
DONE_RGB = (54, 224, 122)
NAMED = {
    "red": (255, 0, 0), "green": (0, 255, 0), "blue": (0, 60, 255), "yellow": (255, 200, 0),
    "orange": (255, 110, 0), "purple": (150, 0, 255), "violet": (150, 60, 255), "pink": (255, 60, 160),
    "magenta": (255, 0, 200), "cyan": (0, 230, 255), "teal": (0, 200, 160), "turquoise": (40, 220, 200),
    "white": (255, 255, 255), "gold": (255, 170, 20), "lime": (150, 255, 0), "indigo": (75, 0, 255),
    "aqua": (0, 255, 220), "amber": (255, 150, 0), "coral": (255, 90, 70), "lavender": (190, 150, 255),
    "jarvis": (76, 201, 255), "arc reactor": (120, 220, 255),
}
KELVIN = {"warm white": 2700, "warm": 2700, "soft white": 3000, "neutral": 4000, "daylight": 5600, "cool white": 6500, "cool": 6500}
SCENES = {
    "focus": {"kelvin": 5600, "brightness": 100},
    "reading": {"kelvin": 4500, "brightness": 90},
    "relax": {"kelvin": 2700, "brightness": 45},
    "night": {"rgb": (255, 80, 10), "brightness": 12},
    "movie": {"rgb": (60, 30, 140), "brightness": 15},
    "party": {"rgb": (255, 0, 200), "brightness": 100},
    "jarvis": {"rgb": (76, 201, 255), "brightness": 80},
}


def parse_color(text: str) -> tuple[tuple[int, int, int] | None, int | None]:
    """'red' / '#ff8800' / 'warm white' / '255,0,0' -> (rgb, kelvin)."""
    t = (text or "").strip().lower()
    if not t:
        return None, None
    for name, k in KELVIN.items():
        if name in t:
            return None, k
    if m := re.search(r"#?([0-9a-f]{6})\b", t):
        h = m.group(1)
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)), None
    if m := re.search(r"(\d{1,3})\D+(\d{1,3})\D+(\d{1,3})", t):
        return tuple(min(255, int(v)) for v in m.groups()), None  # type: ignore[return-value]
    for name in sorted(NAMED, key=len, reverse=True):
        if name in t:
            return NAMED[name], None
    return None, None


def _packet(cmd: str, data: dict) -> bytes:
    return json.dumps({"msg": {"cmd": cmd, "data": data}}).encode()


def _local_ipv4s() -> list[str]:
    ips: set[str] = set()
    try:
        ips.update(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith(("127.", "169.254.")))


# ============================================================================ backends
class LanBulb:
    realtime = True
    name = "LAN"

    def __init__(self) -> None:
        self.ip = ""
        self.device = ""
        self.sku = ""
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("", 4002))
        self._sock.settimeout(0.5)
        for ip in _local_ipv4s():
            try:
                self._sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(GROUP[0]) + socket.inet_aton(ip))
            except OSError:
                pass
        self._scan: dict[str, dict] = {}
        self._status: dict[str, tuple[float, dict]] = {}
        threading.Thread(target=self._recv_loop, name="govee-rx", daemon=True).start()

    def _recv_loop(self) -> None:
        while True:
            try:
                raw, (ip, _port) = self._sock.recvfrom(8192)
                msg = json.loads(raw).get("msg", {})
            except (socket.timeout, ConnectionResetError, ValueError, AttributeError):
                continue
            except OSError:
                time.sleep(1)
                continue
            if msg.get("cmd") == "scan":
                self._scan[ip] = dict(msg.get("data") or {}, ip=ip)
            elif msg.get("cmd") == "devStatus":
                self._status[ip] = (time.time(), msg.get("data") or {})

    def discover(self, seconds: float = 3.0) -> list[dict]:
        self._scan.clear()
        ips = _local_ipv4s()
        sweep = [f"{ip.rsplit('.', 1)[0]}.{n}" for ip in ips for n in range(1, 255)]
        end = time.time() + seconds
        while time.time() < end:
            for ip in ips:
                try:
                    self._sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                    self._sock.sendto(_packet("scan", {"account_topic": "reserve"}), GROUP)
                except OSError:
                    pass
            for target in sweep:  # some routers drop multicast; ask every address directly once
                try:
                    self._sock.sendto(_packet("scan", {"account_topic": "reserve"}), (target, 4001))
                except OSError:
                    pass
            sweep = []
            time.sleep(0.5)
        return list(self._scan.values())

    def connect(self, ip: str, device: str = "") -> bool:
        """Use the saved bulb; if it moved (new DHCP address) find it again by its device id."""
        if ip and self._probe(ip):
            self.ip, self.device = ip, device or self.device
            return True
        for d in self.discover():
            if not device or d.get("device") == device:
                if self._probe(d["ip"]):
                    self.ip, self.device, self.sku = d["ip"], d.get("device", ""), d.get("sku", "")
                    return True
        return False

    def _probe(self, ip: str) -> bool:
        return self._read(ip, 1.2) is not None

    def _read(self, ip: str, timeout: float) -> dict | None:
        asked = time.time()
        try:
            self._sock.sendto(_packet("devStatus", {}), (ip, 4003))
        except OSError:
            return None
        while time.time() - asked < timeout:
            seen = self._status.get(ip)
            if seen and seen[0] >= asked:
                return seen[1]
            time.sleep(0.03)
        return None

    def read(self) -> dict | None:
        return self._read(self.ip, 1.0)

    def _send(self, cmd: str, data: dict) -> None:
        self._sock.sendto(_packet(cmd, data), (self.ip, 4003))

    def power(self, on: bool) -> None:
        self._send("turn", {"value": 1 if on else 0})

    def brightness(self, pct: int) -> None:
        self._send("brightness", {"value": max(1, min(100, int(pct)))})

    def color(self, rgb: tuple[int, int, int]) -> None:
        r, g, b = (max(0, min(255, int(v))) for v in rgb)
        self._send("colorwc", {"color": {"r": r, "g": g, "b": b}, "colorTemInKelvin": 0})

    def kelvin(self, k: int) -> None:
        self._send("colorwc", {"color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": max(2000, min(9000, int(k)))})


class CloudBulb:
    """Govee developer API. Rate-limited (10k requests/day), so status colours only."""

    realtime = False
    name = "cloud"

    def __init__(self, key: str, device: str, sku: str) -> None:
        self.key, self.device, self.sku = key, device, sku
        self._http = httpx.Client(timeout=5, headers={"Govee-API-Key": key, "Content-Type": "application/json"})

    def _post(self, path: str, payload: dict) -> dict:
        r = self._http.post(f"{CLOUD}{path}", json={"requestId": str(uuid.uuid4()), "payload": payload})
        r.raise_for_status()
        return r.json()

    def connect(self, _ip: str = "", device: str = "") -> bool:
        try:
            if not self.device:
                devices = self._http.get(f"{CLOUD}/user/devices").raise_for_status().json().get("data", [])
                bulb = next((d for d in devices if not device or d.get("device") == device), None)
                if not bulb:
                    return False
                self.device, self.sku = bulb["device"], bulb["sku"]
            return self.read() is not None
        except Exception as e:
            log.warning("Govee cloud unavailable: %s", e)
            return False

    def _cap(self, type_: str, instance: str, value) -> None:
        self._post("/device/control", {"sku": self.sku, "device": self.device,
                                       "capability": {"type": f"devices.capabilities.{type_}", "instance": instance, "value": value}})

    def read(self) -> dict | None:
        try:
            caps = self._post("/device/state", {"sku": self.sku, "device": self.device})["payload"]["capabilities"]
        except Exception:
            return None
        v = {c["instance"]: c.get("state", {}).get("value") for c in caps}
        rgb = int(v.get("colorRgb") or 0xFFFFFF)
        return {"onOff": v.get("powerSwitch", 1), "brightness": v.get("brightness", 100),
                "color": {"r": rgb >> 16 & 255, "g": rgb >> 8 & 255, "b": rgb & 255},
                "colorTemInKelvin": v.get("colorTemperatureK") or 0}

    def power(self, on: bool) -> None:
        self._cap("on_off", "powerSwitch", 1 if on else 0)

    def brightness(self, pct: int) -> None:
        self._cap("range", "brightness", max(1, min(100, int(pct))))

    def color(self, rgb: tuple[int, int, int]) -> None:
        r, g, b = (max(0, min(255, int(v))) for v in rgb)
        self._cap("color_setting", "colorRgb", (r << 16) | (g << 8) | b)

    def kelvin(self, k: int) -> None:
        self._cap("color_setting", "colorTemperatureK", max(2000, min(9000, int(k))))


# ============================================================================ engine
class LightSync(threading.Thread):
    def __init__(self, speaker, listener) -> None:
        super().__init__(name="light", daemon=True)
        self.speaker, self.listener = speaker, listener
        self.cfg = self._load_cfg()
        self.bulb: LanBulb | CloudBulb | None = None
        self._lan: LanBulb | None = None
        self._lock = threading.Lock()
        self.status = Status.BOOTING
        self.agent_running = False
        self._flash: tuple[tuple[int, int, int], float] | None = None
        self._active_since = 0.0
        self._idle_since = time.time()
        self._snapshot: dict | None = None  # the user's own light state, restored when JARVIS goes idle
        self._sent: tuple[int, int, int] | None = None
        self._sent_at = 0.0
        self._env = 0.0
        self._next_retry = 0.0
        self._glow_on = False
        self._warned = False
        bus.on("status", lambda p: setattr(self, "status", p.get("status")))
        bus.on("wake", lambda _: self.flash(WAKE_RGB, 0.35))
        self._busy = 0  # agent jobs + desktop agent runs in progress (they overlap)
        for start, end in (("agent_start", "agent_end"), ("job_start", "job_end")):
            # scheduled routines run quietly: they don't light the bulb up (at night especially)
            bus.on(start, lambda p: None if (p or {}).get("quiet") else self._count(+1))
            bus.on(end, lambda p: None if (p or {}).get("quiet") else self._count(-1))
        bus.on("agent_result", lambda r: self.flash(DONE_RGB if r.get("status") == "done" else STATE_RGB[Status.ERROR], 1.2))
        bus.on("setting:light_enabled", self._on_enabled)
        bus.on("setting:light_screen_sync", lambda on: None if on else self._restore())

    def _count(self, d: int) -> None:
        self._busy = max(0, self._busy + d)
        self.agent_running = self._busy > 0

    # ------------------------------------------------------------ config
    def _load_cfg(self) -> dict:
        cfg: dict = {}
        for path in (LEGACY, CONFIG):  # seed from the user's govee-screen-sync app, then our own file
            try:
                cfg.update({k: v for k, v in json.loads(path.read_text()).items() if k in ("ip", "device", "sku", "api_key")})
            except (OSError, ValueError, AttributeError):
                pass
        if os.environ.get("GOVEE_API_KEY"):
            cfg["api_key"] = os.environ["GOVEE_API_KEY"]
        return cfg

    def _save_cfg(self) -> None:
        if isinstance(self.bulb, LanBulb):
            self.cfg.update(ip=self.bulb.ip, device=self.bulb.device or self.cfg.get("device", ""))
        CONFIG.parent.mkdir(exist_ok=True)
        CONFIG.write_text(json.dumps(self.cfg, indent=2))

    # ------------------------------------------------------------ connection
    def _connect(self) -> None:
        self._next_retry = time.time() + 60
        try:
            self._lan = self._lan or LanBulb()
            if self._lan.connect(self.cfg.get("ip", ""), self.cfg.get("device", "")):
                self.bulb = self._lan
                self._save_cfg()
                log.info("Govee bulb on LAN at %s", self._lan.ip)
                bus.emit("light_state", {"backend": "LAN", "ip": self._lan.ip})
                return
        except OSError as e:
            log.warning("Govee LAN unavailable: %s", e)
        if self.cfg.get("api_key"):
            cloud = CloudBulb(self.cfg["api_key"], self.cfg.get("device", ""), self.cfg.get("sku", "H6004"))
            if cloud.connect(device=self.cfg.get("device", "")):
                self.bulb = cloud
                log.info("Govee bulb via cloud API (no sound sync)")
                bus.emit("light_state", {"backend": "cloud"})
                return
        self.bulb = None
        log.warning("Govee bulb not reachable; using the on-screen glow")
        bus.emit("light_state", {"backend": "screen"})
        if not self._warned:
            self._warned = True
            bus.emit("toast", "Govee bulb not reachable - showing JARVIS's status as a screen-edge glow instead. "
                              "I'll keep trying to reconnect.")

    def _on_enabled(self, on: bool) -> None:
        if not on:
            self._restore()
            self._show_glow(None)

    # ------------------------------------------------------------ public
    def flash(self, rgb: tuple[int, int, int], seconds: float) -> None:
        self._flash = (rgb, time.time() + seconds)

    def command(self, action: str, color: str = "", level: int | None = None, scene: str = "") -> str:
        """Voice/tool control. Changes become the user's own state, kept after JARVIS goes idle."""
        if not self.bulb:
            self._connect()
            if not self.bulb:
                return ("The Govee bulb isn't answering on the network (LAN Control off, bulb unplugged, or a "
                        "firewall). Nothing changed.")
        b = self.bulb
        snap = (self._snapshot if self._active_since else None) or self._read() or {"onOff": 1, "brightness": 100, "color": {"r": 255, "g": 255, "b": 255}, "colorTemInKelvin": 0}
        action = (action or "").lower()
        with self._lock:
            try:
                if action == "status":
                    s = self._read() if self._snapshot is None else self._snapshot
                    if not s:
                        return "Couldn't read the bulb."
                    c = s.get("color", {})
                    return (f"Bulb is {'on' if s.get('onOff') else 'off'}, brightness {s.get('brightness')}%, "
                            + (f"{s.get('colorTemInKelvin')}K white." if s.get("colorTemInKelvin") else f"colour RGB {c.get('r')},{c.get('g')},{c.get('b')}."))
                if action in ("off", "on"):
                    b.power(action == "on")
                    snap["onOff"] = 1 if action == "on" else 0
                    msg = f"Light {action}."
                elif action == "brightness":
                    if level is None:
                        return "Give a brightness level 1-100."
                    b.power(True)
                    b.brightness(level)
                    snap.update(onOff=1, brightness=max(1, min(100, int(level))))
                    msg = f"Brightness {snap['brightness']}%."
                elif action == "color":
                    rgb, k = parse_color(color)
                    if not rgb and not k:
                        return f"I don't know the colour '{color}'. Use a name like red, warm white, or a hex code."
                    b.power(True)
                    if k:
                        b.kelvin(k)
                        snap.update(onOff=1, colorTemInKelvin=k)
                    else:
                        b.color(rgb)
                        snap.update(onOff=1, colorTemInKelvin=0, color=dict(zip("rgb", rgb)))
                    if level is not None:
                        b.brightness(level)
                        snap["brightness"] = max(1, min(100, int(level)))
                    msg = f"Light set to {color}."
                elif action == "scene":
                    sc = SCENES.get((scene or color).lower().strip())
                    if (scene or color).lower().strip() in ("screen", "screen sync", "ambient", "sync"):
                        settings.set("light_screen_sync", True)
                        return "Ambient screen sync on: the bulb follows your screen colours while I'm idle."
                    if not sc:
                        return f"Unknown scene. Options: {', '.join(SCENES)}, screen sync."
                    b.power(True)
                    if "kelvin" in sc:
                        b.kelvin(sc["kelvin"])
                        snap.update(colorTemInKelvin=sc["kelvin"])
                    else:
                        b.color(sc["rgb"])
                        snap.update(colorTemInKelvin=0, color=dict(zip("rgb", sc["rgb"])))
                    b.brightness(sc["brightness"])
                    snap.update(onOff=1, brightness=sc["brightness"])
                    msg = f"{scene or color} scene on."
                else:
                    return "Unknown light action."
            except OSError as e:
                return f"Couldn't reach the bulb: {e}"
            if action != "scene" and settings.light_screen_sync:
                settings.set("light_screen_sync", False)
            self._snapshot = snap
            self._sent = None
            self._hold_until = time.time() + 3  # let the user see the change before status colours resume
        return msg + ("" if b.realtime else " (via Govee cloud)")

    # ------------------------------------------------------------ loop
    _hold_until = 0.0

    def run(self) -> None:
        self._connect()
        while True:
            t0 = time.time()
            try:
                self._tick(t0)
            except OSError as e:
                log.warning("light send failed: %s", e)
                self.bulb = None
            except Exception:
                log.exception("light tick failed")
            time.sleep(max(0.0, 1 / FPS - (time.time() - t0)))

    def _read(self) -> dict | None:
        try:
            return self.bulb.read() if self.bulb else None
        except Exception:
            return None

    def _desired(self, now: float) -> tuple[tuple[int, int, int], float] | None:
        """(colour, intensity 0-1) JARVIS wants to show right now, or None for idle."""
        if self._flash and now < self._flash[1]:
            return self._flash[0], 1.0
        st = self.status
        if st == Status.SPEAKING:
            rms = getattr(self.speaker, "playback_rms", 0.0)
            self._env = max(rms, self._env * 0.55)
            return STATE_RGB[st], 0.3 + 0.7 * min(1.0, self._env / 0.12)
        if st == Status.LISTENING:
            lvl = getattr(self.listener, "level", 0.0)
            self._env = max(lvl, self._env * 0.6)
            return STATE_RGB[st], 0.4 + 0.6 * min(1.0, self._env / 0.05)
        if st in (Status.THINKING, Status.TRANSCRIBING):
            return STATE_RGB[st], 0.55 + 0.45 * (0.5 + 0.5 * math.sin(now * 2 * math.pi * 1.1))
        if st == Status.ACTING:
            return STATE_RGB[st], 0.6 + 0.4 * (0.5 + 0.5 * math.sin(now * 2 * math.pi * 1.8))
        if st == Status.ERROR:
            return STATE_RGB[st], 1.0
        if self.agent_running:
            return AGENT_RGB, 0.35 + 0.4 * (0.5 + 0.5 * math.sin(now * 2 * math.pi * 0.35))
        return None

    def _tick(self, now: float) -> None:
        if not settings.light_enabled:
            return
        if not self.bulb and now >= self._next_retry:
            self._connect()
        if now < self._hold_until:
            return
        target = self._desired(now)
        if target is None:
            if self._active_since and now - self._idle_since > 2.0:
                self._restore()
            elif not self._active_since:
                self._idle_ambient(now)
            if self._active_since == 0:
                self._show_glow(None)
            return
        self._idle_since = now
        rgb = tuple(int(c * target[1]) for c in target[0])
        if not self._active_since:
            self._activate()
        if not self.bulb:
            self._show_glow(rgb)
        elif self.bulb.realtime:
            self._send_color(rgb, now)
        elif target[0] != self._sent and now - self._sent_at > 1.0:
            self._send_color(target[0], now)  # cloud: state colour only, no voice animation

    def _activate(self) -> None:
        self._active_since = time.time()
        if not self.bulb:
            return
        with self._lock:
            self._snapshot = self._read() or self._snapshot  # fresh, in case they changed it in the Govee app
            snap = self._snapshot or {}
            if not snap.get("onOff", 1):
                self.bulb.power(True)
            if snap.get("brightness", 100) < 70:
                self.bulb.brightness(100)
        self._sent = None

    def _send_color(self, rgb: tuple[int, int, int], now: float) -> None:
        if self._sent and max(abs(a - b) for a, b in zip(rgb, self._sent)) < 4 and now - self._sent_at < 1.5:
            return
        with self._lock:
            self.bulb.color(rgb)
        self._sent, self._sent_at = rgb, now

    def _restore(self) -> None:
        """Put the bulb back the way the user had it."""
        self._active_since = 0.0
        self._show_glow(None)
        snap, self._sent = self._snapshot, None
        if not self.bulb or not snap or settings.light_screen_sync:
            return
        with self._lock:
            try:
                if snap.get("colorTemInKelvin"):
                    self.bulb.kelvin(snap["colorTemInKelvin"])
                else:
                    c = snap.get("color") or {}
                    self.bulb.color((c.get("r", 255), c.get("g", 255), c.get("b", 255)))
                self.bulb.brightness(snap.get("brightness", 100))
                if not snap.get("onOff", 1):
                    time.sleep(0.15)
                    self.bulb.power(False)
            except OSError as e:
                log.warning("light restore failed: %s", e)

    # ------------------------------------------------------------ idle ambience
    _mss = None

    def _idle_ambient(self, now: float) -> None:
        if not (settings.light_screen_sync and self.bulb and self.bulb.realtime):
            return
        if self._snapshot is None:
            self._snapshot = self._read()
        import mss
        from PIL import Image

        if self._mss is None:
            self._mss = mss.mss()
        mon = self._mss.monitors[1]
        w, h = mon["width"] // 3, mon["height"] // 3
        shot = self._mss.grab({"left": mon["left"] + w, "top": mon["top"] + h, "width": w, "height": h})
        img = Image.frombytes("RGB", shot.size, shot.rgb).resize((48, 27), Image.Resampling.BOX)
        px = [p for p in img.getdata() if max(p) > 18]
        if len(px) < 26:
            rgb = (0, 0, 0)
        else:
            wts = [0.25 + (max(p) - min(p)) / 255 for p in px]
            tot = sum(wts)
            rgb = tuple(round(sum(p[i] * w_ for p, w_ in zip(px, wts)) / tot) for i in range(3))
        if self._sent:
            rgb = tuple(round(0.85 * n + 0.15 * o) for n, o in zip(rgb, self._sent))
        self._send_color(rgb, now)  # type: ignore[arg-type]

    # ------------------------------------------------------------ on-screen fallback
    def _show_glow(self, rgb: tuple[int, int, int] | None) -> None:
        if rgb is None and not self._glow_on:
            return
        self._glow_on = rgb is not None
        bus.emit("light_frame", rgb)
