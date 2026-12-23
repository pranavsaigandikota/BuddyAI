"""Enforced offline mode for the whole BuddyAI process.

Call sites used to ask "is the network allowed?" one by one, so any module that forgot to ask could still
reach the internet. This module installs one Python audit hook instead. While the policy is offline it refuses
every DNS lookup, TCP connection, UDP send and listening socket that is not on this PC or on an explicitly
trusted host, whichever library made the call. Audit hooks cannot be removed once installed. asyncio on Windows
connects without raising an audit event, so its proactor is guarded separately.

What decides the policy, strongest first:

1. ``%ProgramData%\\BuddyAI\\policy.json`` (``/etc/buddyai/policy.json`` elsewhere), written by an administrator.
2. Regulated mode (``modes.py``).
3. The user's own switch, ``data/network_policy.json``.

Anything unreadable fails closed: the policy becomes offline and says why.

Limits, on purpose stated here: the hook covers this Python process. Child processes (PowerShell, MCP servers,
browsers) and Ollama are separate programs, so tools that start them are refused at the tool layer, and
an administrator who needs a hard boundary should add an OS firewall rule. See docs/OFFLINE_AND_ADMIN.md.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import socket
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from config import DATA_DIR

log = logging.getLogger("jarvis.netpolicy")

ADMIN_POLICY_FILE = (
    Path(os.environ.get("ProgramData") or r"C:\ProgramData") / "BuddyAI" / "policy.json"
    if sys.platform == "win32" else Path("/etc/buddyai/policy.json")
)
USER_POLICY_FILE = DATA_DIR / "network_policy.json"
AUDIT_FILE = DATA_DIR / "network_audit.jsonl"
AUDIT_MAX_BYTES = 1_000_000
_POLICY_KEYS = {"offline": bool, "trusted_hosts": list, "allow_shell_offline": bool, "mode": str}


class OfflineBlocked(ConnectionRefusedError):
    """Raised instead of opening a connection. An OSError, so network libraries report it as a failed connection."""


@dataclass(frozen=True)
class NetworkPolicy:
    offline: bool = False
    reason: str = ""
    managed: bool = False                      # set by an administrator; the user cannot change it
    trusted_hosts: tuple[str, ...] = ()        # reachable while offline, e.g. a LAN Ollama host
    allow_shell_offline: bool = False          # PowerShell and MCP programs can open their own connections
    mode: str = ""                             # setup mode an administrator requires, or ""


def _read(path: Path) -> dict[str, Any] | None:
    """The policy at ``path``; None when there is no file. Raises ValueError when it exists but is not valid."""
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ValueError(f"cannot read {path}: {e}") from e
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    for key, value in data.items():
        if key not in _POLICY_KEYS:
            raise ValueError(f"unknown setting {key!r} in {path}")   # a typo must not silently weaken a policy
        if not isinstance(value, _POLICY_KEYS[key]):
            raise ValueError(f"{key!r} in {path} must be a {_POLICY_KEYS[key].__name__}")
    if data.get("mode", "") not in ("", "open", "custom", "developer", "regulated"):
        raise ValueError(f"unknown mode {data['mode']!r} in {path}")
    if not all(isinstance(h, str) and h.strip() for h in data.get("trusted_hosts", [])):
        raise ValueError(f"'trusted_hosts' in {path} must be a list of host names, addresses or networks")
    return data


def resolve(admin_file: Path, user_file: Path, regulated: bool = False, mode_error: str = "") -> NetworkPolicy:
    """Combine the policy sources. Pure, so every precedence rule can be tested."""
    try:
        admin = _read(admin_file)
    except ValueError as e:
        return NetworkPolicy(True, f"The administrator policy is not valid, so Buddy stays offline ({e}).", managed=True)
    try:
        user = _read(user_file) or {}
        user_error = ""
    except ValueError as e:
        user, user_error = {}, str(e)
    if admin is not None:
        # An administrator's file is the only source of exceptions. A user may still choose to be stricter.
        hosts, shell = tuple(admin.get("trusted_hosts", ())), bool(admin.get("allow_shell_offline", False))
        mode = str(admin.get("mode", ""))
        if admin.get("offline", False):
            return NetworkPolicy(True, "Offline mode is set by your administrator.", True, hosts, shell, mode)
        if regulated or mode == "regulated":
            return NetworkPolicy(True, "Regulated mode is offline.", True, hosts, shell, mode)
        if user.get("offline") or user_error or mode_error:
            return NetworkPolicy(True, user_error or mode_error or "You turned on offline mode.", False, hosts, shell, mode)
        return NetworkPolicy(False, "", False, hosts, shell, mode)
    hosts, shell = tuple(user.get("trusted_hosts", ())), bool(user.get("allow_shell_offline", False))
    if regulated:
        return NetworkPolicy(True, "Regulated mode is offline.", True, hosts, False)
    if user_error:
        return NetworkPolicy(True, f"Your network settings are not valid, so Buddy stays offline ({user_error}).")
    if mode_error:
        return NetworkPolicy(True, mode_error, False, hosts, shell)
    if user.get("offline"):
        return NetworkPolicy(True, "You turned on offline mode.", False, hosts, shell)
    return NetworkPolicy(False, "", False, hosts, shell)


_current = NetworkPolicy(True, "The network policy has not loaded yet.")   # closed until reload() succeeds
_loaded = False
_installed = False
_lock = threading.RLock()
_guard = threading.local()          # set while this module itself resolves or logs
_resolved: dict[str, set[str]] = {}
_last_logged: dict[tuple[str, str], float] = {}


def current() -> NetworkPolicy:
    """The policy in force. Scripts that never call install() still get the real policy at their first question."""
    return _current if _loaded else reload()


def offline() -> bool:
    return current().offline


def reload() -> NetworkPolicy:
    global _current, _loaded
    with _lock:
        try:
            from modes import mode_manager

            regulated, mode_error = mode_manager.chosen_regulated(), mode_manager.load_error
        except Exception as e:
            log.exception("setup mode unavailable")
            regulated, mode_error = False, f"The setup mode could not be read, so Buddy stays offline ({e})."
        _current = resolve(ADMIN_POLICY_FILE, USER_POLICY_FILE, regulated, mode_error)
        _resolved.clear()
        _loaded = True
        if _current.offline:
            # Native download helpers do not go through Python sockets; these make them give up on their own.
            os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", OLLAMA_NO_CLOUD="1")
        else:
            for key in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "OLLAMA_NO_CLOUD"):
                os.environ.pop(key, None)
        return _current


def set_user_offline(on: bool) -> tuple[bool, str]:
    """The switch in Settings. Returns (changed, message)."""
    if current().managed and not on:
        return False, _current.reason
    try:
        data = _read(USER_POLICY_FILE) or {}
    except ValueError:
        data = {}
    data["offline"] = bool(on)
    USER_POLICY_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = USER_POLICY_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, USER_POLICY_FILE)
    reload()
    if on:
        return True, "Offline mode is on. Restart Buddy to close connections that were already open."
    return (True, "Offline mode is off.") if not _current.offline else (False, _current.reason)


# ------------------------------------------------------------------ decisions
def _host_text(host: Any) -> str:
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("ascii", "replace")
    return str(host or "").strip().strip("[]").split("%")[0].rstrip(".").lower()


def _address(host: str):
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def host_allowed(host: Any, policy: NetworkPolicy | None = None) -> bool:
    """True when ``host`` may be contacted under ``policy``."""
    p = policy or current()
    if not p.offline:
        return True
    name = _host_text(host)
    if name == "localhost":
        return True
    ip = _address(name)
    if ip is not None and ip.is_loopback:
        return True
    for trusted in p.trusted_hosts:
        t = _host_text(trusted)
        if name and name == t:
            return True
        if ip is None:
            continue
        try:
            if ip in ipaddress.ip_network(t, strict=False):
                return True
        except ValueError:
            if str(ip) in _addresses_of(t):
                return True
    return False


def _addresses_of(name: str) -> set[str]:
    """Addresses of a trusted host name, so connecting to what it resolved to is allowed."""
    if name not in _resolved:
        previous, _guard.busy = getattr(_guard, "busy", False), True
        try:
            _resolved[name] = {info[4][0] for info in socket.getaddrinfo(name, None)}
        except OSError:
            return set()
        finally:
            _guard.busy = previous
    return _resolved[name]


def url_allowed(url: str) -> bool:
    if not offline():
        return True
    text = (url or "").strip()
    host = urlsplit(text if "://" in text else f"//{text}").hostname
    return bool(host) and host_allowed(host)


_WEB_TARGET = re.compile(r"^(?:https?|ftp|wss?|mailto|ms-windows-store)[:]|^www\.", re.I)


def is_web_target(target: str) -> bool:
    return bool(_WEB_TARGET.match((target or "").strip()))


def is_remote_model(model: Any) -> bool:
    """Ollama can list models that run on ollama.com. They look local but send the conversation out."""
    if isinstance(model, dict):
        if model.get("remote_host") or model.get("remote_model"):
            return True
        model = model.get("name") or model.get("model")
    tag = str(model or "").lower().rpartition(":")[2]
    return tag == "cloud" or tag.endswith("-cloud")


def refuse(what: str, target: str = "", *, always: bool = False) -> str:
    """"" when ``what`` may go ahead, else a sentence for the user. The refusal is recorded."""
    if not offline() and not always:
        return ""
    _record("tool", f"{what} {target}".strip())
    return f"Blocked: {what} needs the network and Buddy is offline. {_current.reason}".strip()


def refuse_program(what: str) -> str:
    """For tools that start another program, whose own connections this process cannot see."""
    if not offline() or current().allow_shell_offline:
        return ""
    _record("program", what)
    return (f"Blocked: {what} starts a separate program that could reach the network, and Buddy is offline. "
            f"{_current.reason}").strip()


def check_model(model: Any) -> None:
    """Raise when ``model`` would leave this PC while offline."""
    if offline() and is_remote_model(model):
        _record("model", str(model))
        raise OfflineBlocked(f"{model} runs on ollama.com, and Buddy is offline. Choose a model installed on this PC.")


# ------------------------------------------------------------------ audit trail
def _record(kind: str, target: str) -> None:
    now = time.time()
    key = (kind, target)
    if now - _last_logged.get(key, 0.0) < 10.0:   # a retry loop should not fill the disk
        return
    if len(_last_logged) > 500:
        _last_logged.clear()
    _last_logged[key] = now
    line = json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)), "blocked": kind,
                       "target": target[:300], "reason": _current.reason}, ensure_ascii=False)
    try:
        with _lock:
            AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
            if AUDIT_FILE.exists() and AUDIT_FILE.stat().st_size > AUDIT_MAX_BYTES:
                os.replace(AUDIT_FILE, AUDIT_FILE.with_suffix(".1.jsonl"))
            with AUDIT_FILE.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
    except OSError:
        pass            # a full disk must not turn a refusal into a crash or an allowed connection


def _deny(kind: str, target: str) -> None:
    _guard.busy = True
    try:
        _record(kind, target)
    finally:
        _guard.busy = False
    raise OfflineBlocked(f"Offline mode blocked {kind} to {target}. {_current.reason}")


def _hook(event: str, args: tuple) -> None:
    if not event.startswith(("socket.", "os.startfile", "webbrowser.")) or not _current.offline or getattr(_guard, "busy", False):
        return
    if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
        address = args[1] if len(args) > 1 else None
        if isinstance(address, tuple) and address and not host_allowed(address[0]):
            _deny("connection", f"{address[0]}:{address[1] if len(address) > 1 else ''}")
    elif event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"):
        host = args[0] if args else None
        if host and _host_text(host) != _host_text(socket.gethostname()) and _address(_host_text(host)) is None and not host_allowed(host):
            _deny("DNS lookup", _host_text(host))
    elif event == "socket.bind":
        address = args[1] if len(args) > 1 else None
        # Port 0 is the ordinary local end of an outgoing connection, which is checked when it connects.
        if isinstance(address, tuple) and len(address) > 1 and address[1] != 0 and not host_allowed(address[0]):
            _deny("listening socket", f"{address[0] or '*'}:{address[1]}")
    elif event in ("os.startfile", "webbrowser.open"):
        target = str(args[0]) if args else ""
        if is_web_target(target) and not url_allowed(target):
            _deny("browser", target)


def _guard_proactor() -> None:
    """asyncio on Windows connects with ConnectEx, which raises no audit event, so check at the proactor itself."""
    if sys.platform != "win32":
        return
    from asyncio.windows_events import IocpProactor

    connect, sendto = IocpProactor.connect, IocpProactor.sendto

    def check(address: Any) -> None:
        if _current.offline and isinstance(address, tuple) and address and not host_allowed(address[0]):
            _deny("connection", f"{address[0]}:{address[1] if len(address) > 1 else ''}")

    def guarded_connect(self, conn, address):
        check(address)
        return connect(self, conn, address)

    def guarded_sendto(self, conn, buf, flags=0, addr=None):
        check(addr)
        return sendto(self, conn, buf, flags, addr)

    IocpProactor.connect, IocpProactor.sendto = guarded_connect, guarded_sendto


def install() -> NetworkPolicy:
    """Load the policy and start enforcing it. Safe to call more than once."""
    global _installed
    with _lock:
        policy = reload()
        if not _installed:
            sys.addaudithook(_hook)
            _guard_proactor()
            _installed = True
    if policy.offline:
        log.info("offline mode: %s", policy.reason)
    return policy
