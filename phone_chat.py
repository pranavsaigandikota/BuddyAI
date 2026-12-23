"""Phone ↔ JARVIS text channel (Tailscale-bound HTTP + WebSocket).

Bind only to the Tailscale interface IP (or 127.0.0.1 for dry-run). Auth via shared
token. Inbound texts → ``jarvis.brain.submit(..., "phone")``; replies stream over WS
from bus events. Media served under ``/api/media/...``.

Start: ``start_phone_chat(jarvis)`` after boot. Tray uses ``phone_chat_url()``.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import secrets
import socket
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Callable

try:
    from fastapi import Request
except ImportError:  # pragma: no cover
    Request = Any  # type: ignore[assignment,misc]

from config import DATA_DIR, PHONE, ROOT

log = logging.getLogger("jarvis.phone")

AUTH_PATH = DATA_DIR / "phone_chat_auth.json"
DEVICES_PATH = DATA_DIR / "phone_devices.json"
HTML_PATH = ROOT / "assets" / "phone_chat.html"

_server_thread: threading.Thread | None = None
_uvicorn_server = None
_jarvis_ref = None
_public_url: str | None = None
_token: str = ""
_loop_ready = threading.Event()
_ws_clients: set[Any] = set()
_ws_lock = threading.Lock()
_history: list[dict] = []  # recent chat for reconnect
_HISTORY_MAX = 80


# --------------------------------------------------------------------------- auth / bind
def _load_or_create_token() -> str:
    if PHONE.token.strip():
        return PHONE.token.strip()
    try:
        raw = json.loads(AUTH_PATH.read_text(encoding="utf-8"))
        if raw.get("token"):
            return str(raw["token"])
    except FileNotFoundError:
        pass
    except Exception:
        log.warning("phone_chat_auth.json unreadable; regenerating")
    token = secrets.token_urlsafe(24)
    AUTH_PATH.write_text(json.dumps({"token": token, "created": time.strftime("%Y-%m-%d %H:%M:%S")}, indent=2), encoding="utf-8")
    log.info("Phone chat token written to %s", AUTH_PATH)
    return token


def detect_tailscale_ip() -> str | None:
    """Return Tailscale IPv4 if the CLI or interface is present."""
    import shutil
    import subprocess

    ts = shutil.which("tailscale") or shutil.which("tailscale.exe")
    if ts:
        try:
            r = subprocess.run([ts, "ip", "-4"], capture_output=True, text=True, timeout=8, check=False)
            ip = (r.stdout or "").strip().splitlines()[0].strip() if r.stdout else ""
            if ip and ip.startswith("100."):
                return ip
        except Exception as e:
            log.warning("tailscale ip failed: %s", e)
    # Fallback: look for 100.x interface
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip.startswith("100."):
                return ip
    except Exception:
        pass
    return None


def resolve_bind_host() -> tuple[str, str | None]:
    """Return (bind_host, warning). warning set when Tailscale missing / unsafe bind."""
    if PHONE.host.strip():
        return PHONE.host.strip(), None
    ts = detect_tailscale_ip()
    if ts:
        return ts, None
    if PHONE.allow_all_interfaces:
        return "0.0.0.0", "Bound on all interfaces (JARVIS_PHONE_CHAT_ALLOW_ALL=1); Tailscale not detected."
    return "127.0.0.1", (
        "Tailscale not installed or not connected — phone chat bound to 127.0.0.1 only (local dry-run). "
        "Install Tailscale on PC + phone, sign into the same tailnet, then restart JARVIS."
    )


def phone_chat_url() -> str | None:
    return _public_url


def phone_chat_token() -> str:
    return _token or _load_or_create_token()


# --------------------------------------------------------------------------- bus → WS
def _broadcast(event: str, payload: Any = None) -> None:
    msg = {"type": event, "payload": payload, "t": time.time()}
    if event in ("user_text", "reply_done", "reply_delta", "reply_reset", "phone_share", "status", "hint"):
        if event == "user_text":
            _history.append({"role": "user", "text": str(payload or ""), "t": msg["t"]})
        elif event == "reply_done" and payload:
            _history.append({"role": "assistant", "text": str(payload), "t": msg["t"]})
        elif event == "phone_share" and isinstance(payload, dict):
            _history.append({"role": "assistant", "share": payload, "t": msg["t"]})
        while len(_history) > _HISTORY_MAX:
            _history.pop(0)
    dead = []
    with _ws_lock:
        clients = list(_ws_clients)
    for ws in clients:
        try:
            # starlette WebSocket from other threads
            asyncio.run_coroutine_threadsafe(ws.send_json(msg), ws._jarvis_loop)  # type: ignore[attr-defined]
        except Exception:
            dead.append(ws)
    if dead:
        with _ws_lock:
            for ws in dead:
                _ws_clients.discard(ws)


def _wire_bus() -> None:
    from core import bus

    def on_user(p): _broadcast("user_text", p)
    def on_delta(p): _broadcast("reply_delta", p)
    def on_reset(_): _broadcast("reply_reset", None)
    def on_done(p): _broadcast("reply_done", p)
    def on_status(p): _broadcast("status", p)
    def on_hint(p): _broadcast("hint", p)
    def on_share(p): _broadcast("phone_share", p)

    bus.on("user_text", on_user)
    bus.on("reply_delta", on_delta)
    bus.on("reply_reset", on_reset)
    bus.on("reply_done", on_done)
    bus.on("status", on_status)
    bus.on("hint", on_hint)
    bus.on("phone_share", on_share)


def share_with_phone(path: str, caption: str = "", *, prefer_drive: bool = True) -> dict:
    """Agents / tools: put a file in the phone chat (and try Drive). Emits ``phone_share``."""
    from core import bus
    from phone_share import share_file

    result = share_file(path, prefer_drive=prefer_drive)
    payload = {
        "caption": caption,
        "filename": result["local"]["filename"],
        "media_id": result["local"]["id"],
        "media_url": f"/api/media/{result['local']['id']}",
        "mime": result["local"]["mime_guess"],
        "drive": result.get("drive"),
        "blocked": result.get("blocked"),
    }
    bus.emit("phone_share", payload)
    return payload


# --------------------------------------------------------------------------- per-device tokens & rate limit
_devices_lock = threading.Lock()


def _load_devices() -> dict[str, dict]:
    try:
        if DEVICES_PATH.is_file():
            return json.loads(DEVICES_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _save_devices(devs: dict[str, dict]) -> None:
    DEVICES_PATH.parent.mkdir(parents=True, exist_ok=True)
    DEVICES_PATH.write_text(json.dumps(devs, indent=2), encoding="utf-8")


def issue_device_token(label: str = "phone") -> dict[str, str]:
    """Create a revocable per-device token."""
    dev_id = f"dev_{secrets.token_hex(4)}"
    tok = f"jdev_{secrets.token_urlsafe(24)}"
    with _devices_lock:
        devs = _load_devices()
        devs[dev_id] = {
            "device_id": dev_id,
            "label": label,
            "token": tok,
            "revoked": False,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        _save_devices(devs)
    return {"device_id": dev_id, "label": label, "token": tok}


def revoke_device_token(device_id: str) -> bool:
    with _devices_lock:
        devs = _load_devices()
        if device_id not in devs:
            return False
        devs[device_id]["revoked"] = True
        _save_devices(devs)
    return True


def list_devices() -> list[dict]:
    with _devices_lock:
        devs = _load_devices()
    return [
        {k: v for k, v in d.items() if k != "token"}
        for d in devs.values()
    ]


class RateLimiter:
    """Sliding-window rate limiter per client key."""

    def __init__(self, max_calls: int = 60, window_s: float = 60.0) -> None:
        self.max_calls = max_calls
        self.window_s = window_s
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_s
        with self._lock:
            q = self._hits[key]
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= self.max_calls:
                return False
            q.append(now)
            return True


_rate_limiter = RateLimiter(max_calls=90, window_s=60.0)
_remote_limiter = RateLimiter(max_calls=12, window_s=60.0)


def is_vpn_or_local_ip(ip_str: str | None) -> bool:
    """Allow only loopback or Tailscale CGNAT (100.64.0.0/10) for sensitive remote control."""
    if not ip_str:
        return False
    host = ip_str.split("%")[0].strip()
    try:
        addr = ipaddress.ip_address(host)
        if addr.is_loopback:
            return True
        if isinstance(addr, ipaddress.IPv4Address):
            return addr in ipaddress.ip_network("100.64.0.0/10")
        return False
    except ValueError:
        return False


# --------------------------------------------------------------------------- FastAPI app
def authenticate_token(header_token: str | None, query_token: str | None) -> str | None:
    """Return device_id ('primary' or 'dev_...') if valid and not revoked, else None."""
    got = (header_token or query_token or "").strip()
    if got.lower().startswith("bearer "):
        got = got[7:].strip()
    if not got:
        return None
    if _token:
        try:
            if secrets.compare_digest(got, _token):
                return "primary"
        except (TypeError, ValueError):
            pass
    with _devices_lock:
        devs = _load_devices()
    for dev_id, info in devs.items():
        if info.get("revoked"):
            continue
        tok = info.get("token", "")
        if tok and secrets.compare_digest(got, tok):
            return dev_id
    return None


def _check_token(header_token: str | None, query_token: str | None) -> bool:
    return authenticate_token(header_token, query_token) is not None


def build_app(send_text: Callable[[str], None], ready_check: Callable[[], bool]):
    from fastapi import FastAPI, File, Header, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
    from fastapi.responses import FileResponse, HTMLResponse
    from phone_share import drive_status, queue_image_b64, resolve_media, store_bytes, store_b64
    from safety_gate import gate
    from wake_lan import send_wol, wol_report, parse_mac_arg

    app = FastAPI(title="JARVIS Phone Chat", docs_url=None, redoc_url=None)

    def _notify_approval(req) -> None:
        _broadcast("approval_request", {
            "req_id": req.req_id,
            "tool": req.tool,
            "args": req.args,
            "risk_tier": req.risk_tier.value,
            "summary": req.summary,
            "second_confirm": req.second_confirm,
        })

    gate.set_async_notifier(_notify_approval)

    def require(auth: str | None, x_token: str | None, q: str | None = None, client_ip: str = "unknown") -> str:
        if not _rate_limiter.allow(client_ip):
            raise HTTPException(429, "rate limit exceeded")
        dev_id = authenticate_token(auth or x_token, q)
        if not dev_id:
            raise HTTPException(401, "bad or missing token")
        return dev_id

    @app.get("/")
    async def index():
        if HTML_PATH.is_file():
            return HTMLResponse(HTML_PATH.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>JARVIS phone chat</h1><p>Missing assets/phone_chat.html</p>")

    @app.get("/api/health")
    async def health():
        return {
            "ok": True,
            "ready": ready_check(),
            "tailscale_ip": detect_tailscale_ip(),
            "url": _public_url,
        }

    @app.get("/api/status")
    async def status(
        authorization: str | None = Header(None),
        x_jarvis_token: str | None = Header(None, alias="X-Jarvis-Token"),
        token: str | None = Query(None),
    ):
        require(authorization, x_jarvis_token, token)
        return {
            "ready": ready_check(),
            "url": _public_url,
            "drive": drive_status(),
            "wol": wol_report(),
            "history": _history[-40:],
        }

    @app.post("/api/message")
    async def message(
        body: dict,
        authorization: str | None = Header(None),
        x_jarvis_token: str | None = Header(None, alias="X-Jarvis-Token"),
        token: str | None = Query(None),
    ):
        require(authorization, x_jarvis_token, token)
        text = (body.get("text") or "").strip()
        images = body.get("images") or []  # list of base64 jpeg/png
        if not text and not images:
            raise HTTPException(400, "empty message")
        if not ready_check():
            raise HTTPException(503, "JARVIS not ready yet")
        for img in images[:4]:
            if isinstance(img, str) and img:
                # strip data URL prefix if present
                if "," in img and img.strip().startswith("data:"):
                    img = img.split(",", 1)[1]
                queue_image_b64(img)
                try:
                    store_b64(img, "phone.jpg")
                except Exception:
                    pass
        if images and not text:
            text = "(image from phone)"
        elif images:
            text = text + "\n[Attached: image from phone]"
        send_text(text)
        return {"ok": True, "queued": True}

    @app.post("/api/upload")
    async def upload(
        file: UploadFile = File(...),
        authorization: str | None = Header(None),
        x_jarvis_token: str | None = Header(None, alias="X-Jarvis-Token"),
        token: str | None = Query(None),
    ):
        require(authorization, x_jarvis_token, token)
        data = await file.read()
        if len(data) > 25 * 1024 * 1024:
            raise HTTPException(413, "file too large (25 MB max)")
        meta = store_bytes(data, file.filename or "upload.bin", inbound=True)
        mime = meta["mime_guess"]
        if mime.startswith("image/"):
            import base64
            queue_image_b64(base64.b64encode(data).decode("ascii"))
        return {"ok": True, **meta, "media_url": f"/api/media/{meta['id']}"}

    @app.get("/api/media/{media_id}")
    async def media(
        media_id: str,
        authorization: str | None = Header(None),
        x_jarvis_token: str | None = Header(None, alias="X-Jarvis-Token"),
        token: str | None = Query(None),
    ):
        require(authorization, x_jarvis_token, token)
        path = resolve_media(media_id)
        if not path:
            raise HTTPException(404, "not found")
        return FileResponse(path, filename=path.name)

    @app.post("/api/share")
    async def share_endpoint(
        body: dict,
        authorization: str | None = Header(None),
        x_jarvis_token: str | None = Header(None, alias="X-Jarvis-Token"),
        token: str | None = Query(None),
    ):
        require(authorization, x_jarvis_token, token)
        path = body.get("path")
        if not path or not Path(path).is_file():
            raise HTTPException(400, "path required and must exist on PC")
        return share_with_phone(path, caption=body.get("caption") or "", prefer_drive=bool(body.get("drive", True)))

    @app.get("/api/wol")
    async def wol_get(
        authorization: str | None = Header(None),
        x_jarvis_token: str | None = Header(None, alias="X-Jarvis-Token"),
        token: str | None = Query(None),
    ):
        require(authorization, x_jarvis_token, token)
        return wol_report()

    @app.post("/api/wake")
    async def wake(
        body: dict | None = None,
        authorization: str | None = Header(None),
        x_jarvis_token: str | None = Header(None, alias="X-Jarvis-Token"),
        token: str | None = Query(None),
    ):
        """Send WoL from this PC (only useful if another device is asleep on the LAN —
        a cold *this* PC cannot answer HTTP). Prefer an always-on LAN helper for waking this machine."""
        require(authorization, x_jarvis_token, token)
        body = body or {}
        try:
            mac = parse_mac_arg(body.get("mac"))
            return send_wol(mac, broadcast=body.get("broadcast") or "255.255.255.255")
        except Exception as e:
            raise HTTPException(400, str(e)) from e

    @app.get("/api/approvals")
    async def approvals_list(
        authorization: str | None = Header(None),
        x_jarvis_token: str | None = Header(None, alias="X-Jarvis-Token"),
        token: str | None = Query(None),
    ):
        require(authorization, x_jarvis_token, token)
        return {"pending": gate.list_pending()}

    @app.post("/api/approvals/{req_id}/decide")
    async def approvals_decide(
        req_id: str,
        body: dict,
        request: Request,
        authorization: str | None = Header(None),
        x_jarvis_token: str | None = Header(None, alias="X-Jarvis-Token"),
        token: str | None = Query(None),
    ):
        ip = request.client.host if request.client else "unknown"
        dev_id = require(authorization, x_jarvis_token, token, client_ip=ip)
        approved = bool(body.get("approved", False))
        ok = gate.resolve_approval(req_id, approved, decided_by=f"phone:{dev_id}")
        if not ok:
            raise HTTPException(404, "approval request not found or already resolved")
        _broadcast("approval_resolved", {"req_id": req_id, "approved": approved, "by": dev_id})
        return {"ok": True, "req_id": req_id, "approved": approved}

    @app.get("/api/devices")
    async def devices_get(
        authorization: str | None = Header(None),
        x_jarvis_token: str | None = Header(None, alias="X-Jarvis-Token"),
        token: str | None = Query(None),
    ):
        require(authorization, x_jarvis_token, token)
        return {"devices": list_devices()}

    @app.post("/api/devices/issue")
    async def devices_issue(
        body: dict | None = None,
        authorization: str | None = Header(None),
        x_jarvis_token: str | None = Header(None, alias="X-Jarvis-Token"),
        token: str | None = Query(None),
    ):
        dev_id = require(authorization, x_jarvis_token, token)
        if dev_id != "primary":
            raise HTTPException(403, "only primary token can issue device tokens")
        label = str((body or {}).get("label") or "phone")[:40]
        return issue_device_token(label)

    @app.post("/api/devices/revoke")
    async def devices_revoke(
        body: dict,
        authorization: str | None = Header(None),
        x_jarvis_token: str | None = Header(None, alias="X-Jarvis-Token"),
        token: str | None = Query(None),
    ):
        dev_id = require(authorization, x_jarvis_token, token)
        if dev_id != "primary":
            raise HTTPException(403, "only primary token can revoke device tokens")
        target = str(body.get("device_id") or "")
        if not revoke_device_token(target):
            raise HTTPException(404, "device_id not found")
        return {"ok": True, "revoked": target}

    @app.post("/api/voice")
    async def voice_memo(
        file: UploadFile = File(...),
        authorization: str | None = Header(None),
        x_jarvis_token: str | None = Header(None, alias="X-Jarvis-Token"),
        token: str | None = Query(None),
    ):
        require(authorization, x_jarvis_token, token)
        data = await file.read()
        if not data:
            raise HTTPException(400, "empty voice memo")
        stored = store_bytes(data, file.filename or "voice_memo.webm")
        _broadcast("phone_voice_memo", {"media_id": stored["id"], "filename": stored["filename"]})
        if ready_check():
            send_text(f"[Voice memo attached: {stored['path']}]")
        return {"ok": True, "media_id": stored["id"], "url": f"/api/media/{stored['id']}"}

    @app.get("/api/remote/desktop")
    async def remote_desktop_info(
        authorization: str | None = Header(None),
        x_jarvis_token: str | None = Header(None, alias="X-Jarvis-Token"),
        token: str | None = Query(None),
    ):
        require(authorization, x_jarvis_token, token)
        ts_ip = detect_tailscale_ip()
        return {
            "tailscale_ip": ts_ip,
            "sunshine_moonlight": {
                "host": ts_ip or "127.0.0.1",
                "port": 47989,
                "guide": "docs/REMOTE_DESKTOP.md",
            },
            "rustdesk": {
                "host": ts_ip or "127.0.0.1",
                "port": 21118,
                "guide": "docs/REMOTE_DESKTOP.md",
            },
        }

    @app.get("/api/remote/audit")
    async def remote_audit_get(
        authorization: str | None = Header(None),
        x_jarvis_token: str | None = Header(None, alias="X-Jarvis-Token"),
        token: str | None = Query(None),
    ):
        require(authorization, x_jarvis_token, token)
        return {"audit": gate.store.recent_remote_audit(40)}

    @app.post("/api/remote/power")
    async def remote_power(
        body: dict,
        request: Request,
        authorization: str | None = Header(None),
        x_jarvis_token: str | None = Header(None, alias="X-Jarvis-Token"),
        token: str | None = Query(None),
    ):
        ip = request.client.host if request.client else "unknown"
        dev_id = require(authorization, x_jarvis_token, token, client_ip=ip)
        if not _remote_limiter.allow(ip):
            raise HTTPException(429, "remote power rate limit exceeded")
        if not is_vpn_or_local_ip(ip):
            gate.store.log_remote_audit(dev_id, ip, "remote_power", "blocked_non_vpn", str(body))
            raise HTTPException(403, "remote power requires Tailscale VPN or localhost")
        action = str(body.get("action") or "").lower().strip()
        if action not in ("wake", "sleep", "shutdown", "restart"):
            raise HTTPException(400, "action must be wake, sleep, shutdown, or restart")
        if action in ("sleep", "shutdown", "restart") and body.get("confirm") is not True:
            gate.store.log_remote_audit(dev_id, ip, action, "awaiting_second_confirm", "confirm=true required")
            raise HTTPException(409, f"Second confirmation required: resend with confirm=true to {action}")
        if action == "wake":
            try:
                mac = parse_mac_arg(body.get("mac"))
                res = send_wol(mac, broadcast=body.get("broadcast") or "255.255.255.255")
                gate.store.log_remote_audit(dev_id, ip, "wake", "executed", json.dumps(res))
                return res
            except Exception as e:
                gate.store.log_remote_audit(dev_id, ip, "wake", "error", str(e))
                raise HTTPException(400, str(e)) from e
        # Dry-run safe mode by default unless execute=true and confirmed
        if not body.get("execute", False):
            gate.store.log_remote_audit(dev_id, ip, action, "dry_run_confirmed", "no OS power call")
            return {"ok": True, "action": action, "dry_run": True}
        gate.store.log_remote_audit(dev_id, ip, action, "execution_disabled", "dry-run only")
        raise HTTPException(503, "Remote sleep, shutdown, and restart are currently dry-run only.")

    @app.post("/api/builds/{session_id}/comment")
    async def build_comment_endpoint(
        session_id: str,
        body: dict,
        authorization: str | None = Header(None),
        x_jarvis_token: str | None = Header(None, alias="X-Jarvis-Token"),
        token: str | None = Query(None),
    ):
        require(authorization, x_jarvis_token, token)
        from web_builder import add_build_comment
        try:
            sess = add_build_comment(session_id, str(body.get("comment") or ""))
            _broadcast("build_comment", {"session_id": session_id, "comment": body.get("comment")})
            return {"ok": True, "session_id": session_id, "pending_comments": len(sess.get("pending_comments", []))}
        except FileNotFoundError as e:
            raise HTTPException(404, str(e)) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket, token: str | None = Query(None)):
        # Accept then auth (so phone gets a clear close reason)
        await ws.accept()
        header_tok = ws.headers.get("authorization") or ws.headers.get("x-jarvis-token")
        if not _check_token(header_tok, token):
            await ws.send_json({"type": "error", "payload": "unauthorized"})
            await ws.close(code=4401)
            return
        ws._jarvis_loop = asyncio.get_running_loop()  # type: ignore[attr-defined]
        with _ws_lock:
            _ws_clients.add(ws)
        try:
            await ws.send_json({
                "type": "hello",
                "payload": {
                    "ready": ready_check(),
                    "history": _history[-40:],
                    "url": _public_url,
                },
            })
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    msg = {"type": "message", "text": raw}
                kind = msg.get("type") or "message"
                if kind == "ping":
                    await ws.send_json({"type": "pong", "t": time.time()})
                    continue
                if kind in ("message", "chat"):
                    text = (msg.get("text") or "").strip()
                    images = msg.get("images") or []
                    if not text and not images:
                        continue
                    if not ready_check():
                        await ws.send_json({"type": "error", "payload": "JARVIS not ready yet"})
                        continue
                    for img in images[:4]:
                        if isinstance(img, str) and img:
                            if "," in img and img.strip().startswith("data:"):
                                img = img.split(",", 1)[1]
                            queue_image_b64(img)
                    if images and not text:
                        text = "(image from phone)"
                    elif images:
                        text = text + "\n[Attached: image from phone]"
                    send_text(text)
        except WebSocketDisconnect:
            pass
        finally:
            with _ws_lock:
                _ws_clients.discard(ws)

    return app


# --------------------------------------------------------------------------- lifecycle
def start_phone_chat(jarvis) -> str | None:
    """Start uvicorn in a daemon thread. Returns public URL or None if disabled/failed."""
    global _server_thread, _uvicorn_server, _jarvis_ref, _public_url, _token

    if not PHONE.enabled:
        log.info("Phone chat disabled (JARVIS_PHONE_CHAT=0)")
        return None
    if _server_thread and _server_thread.is_alive():
        return _public_url

    _jarvis_ref = jarvis
    _token = _load_or_create_token()
    bind, warning = resolve_bind_host()
    import net_policy

    if not net_policy.host_allowed(bind):
        log.info(net_policy.refuse("phone chat"))
        return None
    if warning:
        log.warning(warning)
        try:
            from core import bus
            bus.emit("toast", warning)
        except Exception:
            pass

    def send_text(text: str) -> None:
        j = _jarvis_ref
        if not j:
            return
        # Prefer phone source so turns are distinguishable; fall back to send_text.
        try:
            j.brain.submit(text, "phone")
        except Exception:
            j.send_text(text)

    def ready_check() -> bool:
        j = _jarvis_ref
        return bool(j and getattr(j, "ready", None) and j.ready.is_set())

    try:
        import uvicorn
    except ImportError:
        log.error("uvicorn not installed — pip install uvicorn fastapi")
        return None

    app = build_app(send_text, ready_check)
    _wire_bus()

    host_for_url = bind if bind not in ("0.0.0.0", "") else (detect_tailscale_ip() or "127.0.0.1")
    _public_url = f"http://{host_for_url}:{PHONE.port}"

    config = uvicorn.Config(app, host=bind, port=PHONE.port, log_level="warning",
                            access_log=False, use_colors=False)
    server = uvicorn.Server(config)
    _uvicorn_server = server

    def run() -> None:
        log.info("Phone chat listening on %s (token in %s)", _public_url, AUTH_PATH)
        try:
            server.run()
        except Exception:
            log.exception("phone chat server crashed")

    _server_thread = threading.Thread(target=run, name="phone-chat", daemon=True)
    _server_thread.start()
    return _public_url


def stop_phone_chat() -> None:
    global _uvicorn_server
    srv = _uvicorn_server
    if srv is not None:
        srv.should_exit = True
        _uvicorn_server = None
