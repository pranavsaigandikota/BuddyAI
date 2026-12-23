"""Govee bulbs as Buddy's status lights, synced to the voice and thinking light show.

Backends, tried in order:
1. LAN (UDP 4001/4002/4003, needs "LAN Control" on in the Govee app) - fast enough for sound sync & light shows.
2. Govee cloud API (key in GOVEE_API_KEY or data/light.json "api_key") - status colours only, no sound sync.
3. Nothing reachable: an on-screen edge glow (``light_frame`` events, drawn by the HUD) takes its place,
   and the bulbs are retried every minute.

Supports multiple Govee bulbs simultaneously (saved under ``bulbs`` in data/light.json) and runs a
multi-bulb chasing/color-shifting light show while Buddy is thinking.
When Buddy goes back to idle each bulb returns to whatever it showed before (or follows the screen
if "ambient screen sync" is on).
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import socket
import subprocess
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
THINKING_PALETTE = (
    (143, 124, 255),  # violet
    (50, 210, 255),   # electric cyan
    (210, 80, 255),   # magenta
    (76, 175, 255),   # arc blue
)
AGENT_RGB = (255, 159, 67)  # background agent team at work while Buddy is otherwise idle
WAKE_RGB = (200, 245, 255)
DONE_RGB = (54, 224, 122)
NAMED = {
    "red": (255, 0, 0), "green": (0, 255, 0), "blue": (0, 60, 255), "yellow": (255, 200, 0),
    "orange": (255, 110, 0), "purple": (150, 0, 255), "violet": (150, 60, 255), "pink": (255, 60, 160),
    "magenta": (255, 0, 200), "cyan": (0, 230, 255), "teal": (0, 200, 160), "turquoise": (40, 220, 200),
    "white": (255, 255, 255), "gold": (255, 170, 20), "lime": (150, 255, 0), "indigo": (75, 0, 255),
    "aqua": (0, 255, 220), "amber": (255, 150, 0), "coral": (255, 90, 70), "lavender": (190, 150, 255),
    "buddy": (76, 201, 255), "jarvis": (76, 201, 255), "arc reactor": (120, 220, 255),
}
KELVIN = {"warm white": 2700, "warm": 2700, "soft white": 3000, "neutral": 4000, "daylight": 5600, "cool white": 6500, "cool": 6500}
SCENES = {
    "focus": {"kelvin": 5600, "brightness": 100},
    "reading": {"kelvin": 4500, "brightness": 90},
    "relax": {"kelvin": 2700, "brightness": 45},
    "night": {"rgb": (255, 80, 10), "brightness": 12},
    "movie": {"rgb": (60, 30, 140), "brightness": 15},
    "party": {"rgb": (255, 0, 200), "brightness": 100},
    "buddy": {"rgb": (76, 201, 255), "brightness": 80},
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


def _lerp_rgb(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return (
        round(a[0] + (b[0] - a[0]) * t),
        round(a[1] + (b[1] - a[1]) * t),
        round(a[2] + (b[2] - a[2]) * t),
    )


def _palette_color(palette: tuple[tuple[int, int, int], ...], phase: float) -> tuple[int, int, int]:
    n = len(palette)
    pos = phase % n
    i0 = int(pos) % n
    i1 = (i0 + 1) % n
    return _lerp_rgb(palette[i0], palette[i1], pos - int(pos))


# ============================================================================ backends
class LanHub:
    """Single shared UDP 4002 socket for discovering and talking to any number of Govee LAN bulbs."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self._sock.bind(("", 4002))
        except OSError as e:
            log.warning("UDP 4002 busy (%s); using ephemeral port for LAN send", e)
            self._sock.bind(("", 0))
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

    def read(self, ip: str, timeout: float = 1.0) -> dict | None:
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

    def send(self, ip: str, cmd: str, data: dict) -> None:
        self._sock.sendto(_packet(cmd, data), (ip, 4003))


class LanBulb:
    realtime = True
    name = "LAN"

    def __init__(self, hub: LanHub, ip: str = "", device: str = "", sku: str = "") -> None:
        self._hub = hub
        self.ip = ip
        self.device = device
        self.sku = sku

    @property
    def id(self) -> str:
        return self.device or self.ip

    def probe(self, timeout: float = 1.2) -> bool:
        return bool(self.ip and self._hub.read(self.ip, timeout) is not None)

    def read(self) -> dict | None:
        return self._hub.read(self.ip, 1.0) if self.ip else None

    def power(self, on: bool) -> None:
        self._hub.send(self.ip, "turn", {"value": 1 if on else 0})

    def brightness(self, pct: int) -> None:
        self._hub.send(self.ip, "brightness", {"value": max(1, min(100, int(pct)))})

    def color(self, rgb: tuple[int, int, int]) -> None:
        r, g, b = (max(0, min(255, int(v))) for v in rgb)
        self._hub.send(self.ip, "colorwc", {"color": {"r": r, "g": g, "b": b}, "colorTemInKelvin": 0})

    def kelvin(self, k: int) -> None:
        self._hub.send(self.ip, "colorwc", {"color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": max(2000, min(9000, int(k)))})


class CloudBulb:
    """Govee developer API. Rate-limited (10k requests/day), so status colours only."""

    realtime = False
    name = "cloud"

    def __init__(self, key: str, device: str, sku: str) -> None:
        self.key, self.device, self.sku = key, device, sku
        self.ip = ""
        self._http = httpx.Client(timeout=5, headers={"Govee-API-Key": key, "Content-Type": "application/json"})

    @property
    def id(self) -> str:
        return self.device or self.sku

    @classmethod
    def discover_all(cls, key: str) -> list[CloudBulb]:
        try:
            http = httpx.Client(timeout=5, headers={"Govee-API-Key": key, "Content-Type": "application/json"})
            devices = http.get(f"{CLOUD}/user/devices").raise_for_status().json().get("data", [])
            bulbs: list[CloudBulb] = []
            for d in devices:
                dev, sku = d.get("device", ""), d.get("sku", "")
                if dev and sku:
                    b = cls(key, dev, sku)
                    if b.read() is not None:
                        bulbs.append(b)
            return bulbs
        except Exception as e:
            log.warning("Govee cloud unavailable: %s", e)
            return []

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
        self.bulbs: list[LanBulb | CloudBulb] = []
        self._lan: LanHub | None = None
        self._lock = threading.Lock()
        self.status = Status.BOOTING
        self.agent_running = False
        self._flash: tuple[tuple[int, int, int], float] | None = None
        self._active_since = 0.0
        self._idle_since = time.time()
        self._snapshots: dict[str, dict] = {}  # each bulb's own state, restored when Buddy goes idle
        self._sent: dict[str, tuple[tuple[int, int, int], float]] = {}
        self._env = 0.0
        self._next_retry = 0.0
        self._glow_on = False
        self._warned = False
        bus.on("status", lambda p: setattr(self, "status", p.get("status")))
        bus.on("wake", lambda _: self.flash(WAKE_RGB, 0.35))
        self._busy = 0  # agent jobs + desktop agent runs in progress (they overlap)
        for start, end in (("agent_start", "agent_end"), ("job_start", "job_end")):
            # scheduled routines run quietly: they don't light the bulbs up (at night especially)
            bus.on(start, lambda p: None if (p or {}).get("quiet") else self._count(+1))
            bus.on(end, lambda p: None if (p or {}).get("quiet") else self._count(-1))
        bus.on("agent_result", lambda r: self.flash(DONE_RGB if r.get("status") == "done" else STATE_RGB[Status.ERROR], 1.2))
        bus.on("setting:light_enabled", self._on_enabled)
        bus.on("setting:light_screen_sync", lambda on: None if on else self._restore())

    @property
    def bulb(self) -> LanBulb | CloudBulb | None:
        return self.bulbs[0] if self.bulbs else None

    def _count(self, d: int) -> None:
        self._busy = max(0, self._busy + d)
        self.agent_running = self._busy > 0

    # ------------------------------------------------------------ config
    def _load_cfg(self) -> dict:
        cfg: dict = {}
        for path in (LEGACY, CONFIG):  # seed from the user's govee-screen-sync app, then our own file
            try:
                raw = json.loads(path.read_text())
                for k in ("ip", "device", "sku", "api_key", "bulbs"):
                    if k in raw:
                        cfg[k] = raw[k]
            except (OSError, ValueError, AttributeError):
                pass
        if os.environ.get("GOVEE_API_KEY"):
            cfg["api_key"] = os.environ["GOVEE_API_KEY"]
        entries: list[dict] = []
        seen: set[str] = set()
        for item in cfg.get("bulbs") or []:
            if isinstance(item, dict) and (item.get("ip") or item.get("device")):
                key = item.get("device") or item.get("ip")
                if key not in seen:
                    seen.add(key)
                    entries.append({"ip": item.get("ip", ""), "device": item.get("device", ""), "sku": item.get("sku", "")})
        if cfg.get("ip") or cfg.get("device"):
            key = cfg.get("device") or cfg.get("ip")
            if key not in seen:
                entries.insert(0, {"ip": cfg.get("ip", ""), "device": cfg.get("device", ""), "sku": cfg.get("sku", "")})
        cfg["bulbs"] = entries
        return cfg

    def _save_cfg(self) -> None:
        lan_bulbs = [b for b in self.bulbs if isinstance(b, LanBulb)]
        if lan_bulbs:
            self.cfg["bulbs"] = [{"ip": b.ip, "device": b.device, "sku": b.sku} for b in lan_bulbs]
            self.cfg["ip"] = lan_bulbs[0].ip
            self.cfg["device"] = lan_bulbs[0].device or self.cfg.get("device", "")
        CONFIG.parent.mkdir(exist_ok=True)
        CONFIG.write_text(json.dumps(self.cfg, indent=2))

    # ------------------------------------------------------------ connection
    def _connect(self, scan_lan: bool = True) -> None:
        self._next_retry = time.time() + 60
        try:
            self._lan = self._lan or LanHub()
            found: dict[str, LanBulb] = {}
            for entry in self.cfg.get("bulbs") or []:
                b = LanBulb(self._lan, entry.get("ip", ""), entry.get("device", ""), entry.get("sku", ""))
                if b.probe(0.8):
                    found[b.id] = b
            if scan_lan:
                for d in self._lan.discover(3.0):
                    b = LanBulb(self._lan, d["ip"], d.get("device", ""), d.get("sku", ""))
                    if b.id not in found and b.probe(0.8):
                        found[b.id] = b
            if found:
                self.bulbs = sorted(found.values(), key=lambda b: (b.ip, b.device))
                self._save_cfg()
                ips = [b.ip for b in self.bulbs]
                log.info("Govee LAN connected (%d bulb%s): %s", len(self.bulbs), "" if len(self.bulbs) == 1 else "s", ", ".join(ips))
                bus.emit("light_state", {"backend": "LAN", "count": len(self.bulbs), "ip": ips[0], "ips": ips})
                return
        except OSError as e:
            log.warning("Govee LAN unavailable: %s", e)
        if self.cfg.get("api_key"):
            cloud_bulbs = CloudBulb.discover_all(self.cfg["api_key"])
            if not cloud_bulbs and self.cfg.get("device"):
                single = CloudBulb(self.cfg["api_key"], self.cfg["device"], self.cfg.get("sku", "H6004"))
                if single.connect(device=self.cfg["device"]):
                    cloud_bulbs = [single]
            if cloud_bulbs:
                self.bulbs = cloud_bulbs
                log.info("Govee cloud connected (%d bulb%s, no sound sync)", len(self.bulbs), "" if len(self.bulbs) == 1 else "s")
                bus.emit("light_state", {"backend": "cloud", "count": len(self.bulbs)})
                return
        self.bulbs = []
        log.warning("Govee bulbs not reachable; using the on-screen glow")
        bus.emit("light_state", {"backend": "screen", "count": 0})
        if not self._warned:
            self._warned = True
            bus.emit("toast", "Govee bulbs not reachable - showing Buddy's status as a screen-edge glow instead. "
                              "I'll keep trying to reconnect.")

    def _on_enabled(self, on: bool) -> None:
        if not on:
            self._restore()
            self._show_glow(None)

    # ------------------------------------------------------------ public
    def flash(self, rgb: tuple[int, int, int], seconds: float) -> None:
        self._flash = (rgb, time.time() + seconds)

    def command(self, action: str, color: str = "", level: int | None = None, scene: str = "") -> str:
        """Voice/tool control. Changes become each bulb's own state, kept after Buddy goes idle."""
        action = (action or "").lower()
        if action == "open_controls":
            script = LEGACY.with_name("app.py")
            pythonw = Path.home() / "anaconda3" / "pythonw.exe"
            if not script.is_file() or not pythonw.is_file():
                return "The Govee Screen Sync app or its Python launcher could not be found."
            try:
                subprocess.Popen([str(pythonw), str(script)], cwd=script.parent)
            except OSError as exc:
                return f"Could not open Govee Screen Sync: {exc}"
            return "Opened the Govee Screen Sync desktop controls."
        if action in ("scan", "discover", "reconnect"):
            with self._lock:
                self._connect(scan_lan=True)
            if not self.bulbs:
                return "No Govee bulbs answered on the network (check LAN Control in the Govee app)."
            return f"Connected to {len(self.bulbs)} Govee bulb{'s' if len(self.bulbs) != 1 else ''}: {', '.join(b.ip or b.device for b in self.bulbs)}."
        if not self.bulbs:
            self._connect(scan_lan=True)
            if not self.bulbs:
                return ("No Govee bulbs are answering on the network (LAN Control off, bulbs unplugged, or a "
                        "firewall). Nothing changed.")
        bulbs = list(self.bulbs)
        realtime = all(b.realtime for b in bulbs)
        with self._lock:
            try:
                if action == "status":
                    parts = []
                    for i, b in enumerate(bulbs, 1):
                        s = (b.read() if not self._active_since else None) or self._snapshots.get(b.id) or b.read()
                        if not s:
                            parts.append(f"Bulb {i} ({b.ip or b.device}): unreachable")
                            continue
                        c = s.get("color", {})
                        desc = f"{s.get('colorTemInKelvin')}K white" if s.get("colorTemInKelvin") else f"RGB {c.get('r')},{c.get('g')},{c.get('b')}"
                        parts.append(f"Bulb {i} ({b.ip or b.device}): {'on' if s.get('onOff') else 'off'}, {s.get('brightness')}%, {desc}")
                    return f"{len(bulbs)} bulb{'s' if len(bulbs) != 1 else ''} connected. " + "; ".join(parts)

                snaps = {
                    b.id: (self._snapshots.get(b.id) if self._active_since else None)
                    or self._read_bulb(b)
                    or {"onOff": 1, "brightness": 100, "color": {"r": 255, "g": 255, "b": 255}, "colorTemInKelvin": 0}
                    for b in bulbs
                }
                if action in ("off", "on"):
                    for b in bulbs:
                        b.power(action == "on")
                        snaps[b.id]["onOff"] = 1 if action == "on" else 0
                    msg = f"{'Lights' if len(bulbs) > 1 else 'Light'} {action}."
                elif action == "brightness":
                    if level is None:
                        return "Give a brightness level 1-100."
                    lvl = max(1, min(100, int(level)))
                    for b in bulbs:
                        b.power(True)
                        b.brightness(lvl)
                        snaps[b.id].update(onOff=1, brightness=lvl)
                    msg = f"Brightness {lvl}%."
                elif action == "color":
                    rgb, k = parse_color(color)
                    if not rgb and not k:
                        return f"I don't know the colour '{color}'. Use a name like red, warm white, or a hex code."
                    for b in bulbs:
                        b.power(True)
                        if k:
                            b.kelvin(k)
                            snaps[b.id].update(onOff=1, colorTemInKelvin=k)
                        else:
                            b.color(rgb)  # type: ignore[arg-type]
                            snaps[b.id].update(onOff=1, colorTemInKelvin=0, color=dict(zip("rgb", rgb)))  # type: ignore[arg-type]
                        if level is not None:
                            lvl = max(1, min(100, int(level)))
                            b.brightness(lvl)
                            snaps[b.id]["brightness"] = lvl
                    msg = f"{'Lights' if len(bulbs) > 1 else 'Light'} set to {color}."
                elif action == "scene":
                    sc_name = (scene or color).lower().strip()
                    if sc_name in ("screen", "screen sync", "screen match", "match screen", "match", "movie sync", "ambient", "sync"):
                        for b in bulbs:
                            b.power(True)
                        settings.set("light_screen_sync", True)
                        return "Ambient screen sync on: the bulbs follow your screen's 4 corners in real time while I'm idle."
                    sc = SCENES.get(sc_name)
                    if not sc:
                        return f"Unknown scene. Options: {', '.join(SCENES)}, screen sync."
                    for b in bulbs:
                        b.power(True)
                        if "kelvin" in sc:
                            b.kelvin(sc["kelvin"])
                            snaps[b.id].update(colorTemInKelvin=sc["kelvin"])
                        else:
                            b.color(sc["rgb"])
                            snaps[b.id].update(colorTemInKelvin=0, color=dict(zip("rgb", sc["rgb"])))
                        b.brightness(sc["brightness"])
                        snaps[b.id].update(onOff=1, brightness=sc["brightness"])
                    msg = f"{scene or color} scene on."
                else:
                    return "Unknown light action."
            except OSError as e:
                return f"Couldn't reach a bulb: {e}"
            if action != "scene" and settings.light_screen_sync:
                settings.set("light_screen_sync", False)
            self._snapshots.update(snaps)
            self._sent.clear()
            self._hold_until = time.time() + 3  # let the user see the change before status colours resume
        return msg + ("" if realtime else " (via Govee cloud)")

    # ------------------------------------------------------------ loop
    _hold_until = 0.0

    def run(self) -> None:
        self._connect(scan_lan=True)
        while True:
            t0 = time.time()
            try:
                self._tick(t0)
            except OSError as e:
                log.warning("light send failed: %s", e)
                self.bulbs = []
            except Exception:
                log.exception("light tick failed")
            time.sleep(max(0.0, 1 / FPS - (time.time() - t0)))

    def _read_bulb(self, b: LanBulb | CloudBulb) -> dict | None:
        try:
            return b.read()
        except Exception:
            return None

    def _desired(self, now: float) -> tuple[str, tuple[int, int, int], float] | None:
        """(mode, base_colour, intensity 0-1) Buddy wants to show right now, or None for idle."""
        if self._flash and now < self._flash[1]:
            return "flash", self._flash[0], 1.0
        st = self.status
        if st == Status.SPEAKING:
            rms = getattr(self.speaker, "playback_rms", 0.0)
            self._env = max(rms, self._env * 0.55)
            return "speaking", STATE_RGB[st], 0.3 + 0.7 * min(1.0, self._env / 0.12)
        if st == Status.LISTENING:
            lvl = getattr(self.listener, "level", 0.0)
            self._env = max(lvl, self._env * 0.6)
            return "listening", STATE_RGB[st], 0.4 + 0.6 * min(1.0, self._env / 0.05)
        if st in (Status.THINKING, Status.TRANSCRIBING):
            return "thinking", STATE_RGB[st], 0.55 + 0.45 * (0.5 + 0.5 * math.sin(now * 2 * math.pi * 1.1))
        if st == Status.ACTING:
            return "acting", STATE_RGB[st], 0.6 + 0.4 * (0.5 + 0.5 * math.sin(now * 2 * math.pi * 1.8))
        if st == Status.ERROR:
            return "error", STATE_RGB[st], 1.0
        if self.agent_running:
            return "agent", AGENT_RGB, 0.35 + 0.4 * (0.5 + 0.5 * math.sin(now * 2 * math.pi * 0.35))
        return None

    def _bulb_rgb(self, mode: str, base_rgb: tuple[int, int, int], intensity: float, index: int, count: int, now: float) -> tuple[int, int, int]:
        """Compute per-bulb RGB so multiple bulbs produce a chasing/color-shifting light show."""
        if mode == "thinking":
            # Chasing comet wave across bulbs + smooth palette cycle
            phase = now * 2 * math.pi * 0.85 - index * (2 * math.pi / max(count, 1))
            wave = 0.25 + 0.75 * (0.5 + 0.5 * math.sin(phase)) ** 1.6
            hue_pos = now * 0.65 + index * (0.6 / max(count, 1))
            rgb = _palette_color(THINKING_PALETTE, hue_pos)
            return tuple(int(c * wave) for c in rgb)  # type: ignore[return-value]
        if mode == "acting" and count > 1:
            phase = now * 2 * math.pi * 1.5 - index * (2 * math.pi / count)
            wave = 0.35 + 0.65 * (0.5 + 0.5 * math.sin(phase))
            return tuple(int(c * wave) for c in base_rgb)  # type: ignore[return-value]
        if mode == "speaking" and count > 1:
            ripple = 0.82 + 0.18 * math.sin(now * 2 * math.pi * 2.0 - index * (math.pi / max(count, 1)))
            lvl = min(1.0, intensity * ripple)
            return tuple(int(c * lvl) for c in base_rgb)  # type: ignore[return-value]
        if mode == "agent" and count > 1:
            phase = now * 2 * math.pi * 0.4 - index * (2 * math.pi / count)
            wave = 0.25 + 0.55 * (0.5 + 0.5 * math.sin(phase))
            return tuple(int(c * wave) for c in base_rgb)  # type: ignore[return-value]
        return tuple(int(c * intensity) for c in base_rgb)  # type: ignore[return-value]

    def _tick(self, now: float) -> None:
        if not settings.light_enabled:
            return
        if not self.bulbs and now >= self._next_retry:
            self._connect(scan_lan=True)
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
        mode, base_rgb, intensity = target
        if not self._active_since:
            self._activate()
        if not self.bulbs:
            rgb = self._bulb_rgb(mode, base_rgb, intensity, 0, 1, now)
            self._show_glow(rgb)
            return
        count = len(self.bulbs)
        for i, b in enumerate(self.bulbs):
            if b.realtime:
                rgb = self._bulb_rgb(mode, base_rgb, intensity, i, count, now)
                self._send_color(b, rgb, now)
            else:
                prev = self._sent.get(b.id)
                if not prev or (base_rgb != prev[0] and now - prev[1] > 1.0):
                    self._send_color(b, base_rgb, now)  # cloud: state colour only, no animation

    def _activate(self) -> None:
        self._active_since = time.time()
        if not self.bulbs:
            return
        with self._lock:
            for b in self.bulbs:
                snap = self._read_bulb(b) or self._snapshots.get(b.id)
                if snap is not None:
                    self._snapshots[b.id] = snap
                snap = snap or {}
                if not snap.get("onOff", 1):
                    b.power(True)
                if snap.get("brightness", 100) < 70:
                    b.brightness(100)
        self._sent.clear()

    def _send_color(self, b: LanBulb | CloudBulb, rgb: tuple[int, int, int], now: float) -> None:
        prev = self._sent.get(b.id)
        if prev and max(abs(a - c) for a, c in zip(rgb, prev[0])) < 4 and now - prev[1] < 1.5:
            return
        with self._lock:
            b.color(rgb)
        self._sent[b.id] = (rgb, now)

    def _restore(self) -> None:
        """Put every bulb back the way the user had it."""
        self._active_since = 0.0
        self._show_glow(None)
        self._sent.clear()
        if not self.bulbs or settings.light_screen_sync:
            return
        with self._lock:
            for b in self.bulbs:
                snap = self._snapshots.get(b.id)
                if not snap:
                    continue
                try:
                    if snap.get("colorTemInKelvin"):
                        b.kelvin(snap["colorTemInKelvin"])
                    else:
                        c = snap.get("color") or {}
                        b.color((c.get("r", 255), c.get("g", 255), c.get("b", 255)))
                    b.brightness(snap.get("brightness", 100))
                    if not snap.get("onOff", 1):
                        time.sleep(0.15)
                        b.power(False)
                except OSError as e:
                    log.warning("light restore failed for %s: %s", b.ip or b.device, e)

    # ------------------------------------------------------------ idle ambience
    _mss = None

    @staticmethod
    def _region_rgb(img) -> tuple[int, int, int]:
        px = [p for p in img.getdata() if max(p) > 18]
        if len(px) < 12:
            return (0, 0, 0)
        wts = [0.25 + (max(p) - min(p)) / 255 for p in px]
        tot = sum(wts)
        rgb = [round(sum(p[i] * w_ for p, w_ in zip(px, wts)) / tot) for i in range(3)]
        peak = max(rgb)
        if 18 < peak < 96:
            scale = 96 / peak
            rgb = [min(255, round(v * scale)) for v in rgb]
        return tuple(rgb)  # type: ignore[return-value]

    def _idle_ambient(self, now: float) -> None:
        realtime_bulbs = [b for b in self.bulbs if b.realtime]
        if not (settings.light_screen_sync and realtime_bulbs):
            return
        for b in realtime_bulbs:
            if b.id not in self._snapshots:
                snap = self._read_bulb(b)
                if snap is not None:
                    self._snapshots[b.id] = snap
        import mss
        from PIL import Image

        if self._mss is None:
            self._mss = mss.mss()
        mon = self._mss.monitors[1]
        mw, mh = mon["width"] // 3, mon["height"] // 3
        shot = self._mss.grab({"left": mon["left"] + mw, "top": mon["top"] + mh, "width": mw, "height": mh})
        img = Image.frombytes("RGB", shot.size, shot.rgb).resize((48, 27), Image.Resampling.BOX)
        w, h = img.size
        if len(realtime_bulbs) == 1:
            rgbs = [self._region_rgb(img)]
        else:
            hw, hh = max(1, w // 2), max(1, h // 2)
            corners = (
                (0, 0, hw, hh),    # middle top-left
                (hw, 0, w, hh),    # middle top-right
                (0, hh, hw, h),    # middle bottom-left
                (hw, hh, w, h),    # middle bottom-right
            )
            rgbs = [self._region_rgb(img.crop(box)) for box in corners]
        for i, b in enumerate(realtime_bulbs):
            rgb = rgbs[i % len(rgbs)]
            prev = self._sent.get(b.id)
            out_rgb = tuple(round(0.85 * n + 0.15 * o) for n, o in zip(rgb, prev[0])) if prev else rgb
            self._send_color(b, out_rgb, now)  # type: ignore[arg-type]

    # ------------------------------------------------------------ on-screen fallback
    def _show_glow(self, rgb: tuple[int, int, int] | None) -> None:
        if rgb is None and not self._glow_on:
            return
        self._glow_on = rgb is not None
        bus.emit("light_frame", rgb)
