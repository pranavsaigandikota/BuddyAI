"""Wake-on-LAN helpers + NIC discovery for remote power-on via the phone channel.

Tailscale alone cannot wake a fully powered-off PC. Something already on the LAN
(router WoL, Raspberry Pi, second PC, or phone on the same Wi‑Fi) must send the
magic packet. This module: detects MACs, reports adapter WoL flags, sends packets
when called from an on-LAN / tailnet peer while this process is up (useless for a
cold machine — use an always-on box for that), and persists preferred MAC in data/.
"""
from __future__ import annotations

import json
import logging
import re
import socket
import struct
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from config import DATA_DIR, PHONE

log = logging.getLogger("jarvis.wake")

STATE_PATH = DATA_DIR / "wake_lan.json"
_MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}([:-]?)){5}[0-9A-Fa-f]{2}$")


@dataclass
class NicInfo:
    name: str
    mac: str
    status: str
    wol_magic: str | None = None  # Enabled / Disabled / unknown
    preferred: bool = False


def normalize_mac(mac: str) -> str:
    hexes = re.findall(r"[0-9A-Fa-f]{2}", mac)
    if len(hexes) != 6:
        raise ValueError(f"invalid MAC: {mac!r}")
    return ":".join(h.upper() for h in hexes)


def magic_packet(mac: str) -> bytes:
    mac = normalize_mac(mac)
    raw = bytes(int(x, 16) for x in mac.split(":"))
    return b"\xff" * 6 + raw * 16


def send_wol(mac: str, broadcast: str = "255.255.255.255", port: int | None = None) -> dict:
    """Send a Wake-on-LAN magic packet (UDP broadcast). Returns status dict."""
    port = PHONE.wake_udp_port if port is None else port
    pkt = magic_packet(mac)
    mac_n = normalize_mac(mac)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(pkt, (broadcast, port))
    finally:
        sock.close()
    log.info("WoL magic packet sent to %s via %s:%s", mac_n, broadcast, port)
    return {"ok": True, "mac": mac_n, "broadcast": broadcast, "port": port}


def _ps(cmd: str) -> str:
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command", cmd],
            capture_output=True, text=True, timeout=20, check=False,
        )
        return (r.stdout or "").strip()
    except Exception as e:
        log.warning("powershell failed: %s", e)
        return ""


def list_nics() -> list[NicInfo]:
    """Enumerate Ethernet/Wi‑Fi adapters with MAC + Wake on Magic Packet if available."""
    raw = _ps(
        "Get-NetAdapter | Where-Object { $_.MacAddress } | "
        "ForEach-Object { "
        "  $wol = (Get-NetAdapterAdvancedProperty -Name $_.Name -DisplayName 'Wake on Magic Packet' "
        "         -ErrorAction SilentlyContinue).DisplayValue; "
        "  '{0}|{1}|{2}|{3}' -f $_.Name, $_.MacAddress, $_.Status, $wol "
        "}"
    )
    nics: list[NicInfo] = []
    for line in raw.splitlines():
        parts = line.split("|")
        if len(parts) < 3:
            continue
        name, mac, status = parts[0].strip(), parts[1].strip().replace("-", ":"), parts[2].strip()
        wol = parts[3].strip() if len(parts) > 3 and parts[3].strip() else None
        try:
            mac = normalize_mac(mac)
        except ValueError:
            continue
        nics.append(NicInfo(name=name, mac=mac, status=status, wol_magic=wol))
    pref = load_state().get("preferred_mac")
    if pref:
        for n in nics:
            if n.mac == normalize_mac(pref):
                n.preferred = True
    return nics


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception:
        log.warning("wake_lan.json unreadable")
        return {}


def save_state(**kwargs) -> dict:
    cur = load_state()
    cur.update(kwargs)
    STATE_PATH.write_text(json.dumps(cur, indent=2), encoding="utf-8")
    return cur


def _is_virtual(name: str) -> bool:
    n = name.lower()
    return any(x in n for x in ("vethernet", "hyper-v", "wsl", "virtual", "loopback", "bluetooth", "vpn", "tailscale"))


def ensure_preferred_mac() -> str | None:
    """Pick physical Ethernet (even if down) else Up Wi‑Fi; skip virtual NICs."""
    st = load_state()
    if st.get("preferred_mac"):
        try:
            return normalize_mac(st["preferred_mac"])
        except ValueError:
            pass
    nics = [n for n in list_nics() if not _is_virtual(n.name)]
    if not nics:
        nics = list_nics()
    if not nics:
        return None
    ranked = sorted(
        nics,
        key=lambda n: (
            0 if "ethernet" in n.name.lower() else
            1 if "wi-fi" in n.name.lower() or "wifi" in n.name.lower() else 2,
            0 if n.status.lower() == "up" else 1,
            n.name,
        ),
    )
    mac = ranked[0].mac
    save_state(preferred_mac=mac, preferred_name=ranked[0].name)
    return mac


def wol_report() -> dict:
    """Human-facing status for phone UI / tray / docs."""
    nics = [asdict(n) for n in list_nics()]
    pref = ensure_preferred_mac()
    return {
        "preferred_mac": pref,
        "nics": nics,
        "adapter_wol_ok": any((n.get("wol_magic") or "").lower() == "enabled" for n in nics),
        "reality": (
            "Tailscale cannot wake a cold PC by itself. Keep a phone on the same Wi‑Fi, a Raspberry Pi, "
            "or a router WoL feature on the LAN to send the magic packet to the MAC below. "
            "Also enable Wake-on-LAN in BIOS/UEFI (often under Power / PCIE / ErP)."
        ),
        "bios_checklist": [
            "Reboot → enter BIOS/UEFI (Del/F2/F10).",
            "Enable Wake on LAN / Wake on PCIE / Power on by PCI-E.",
            "Disable ErP / Deep Sleep / 'Allow wake timers' conflicts if listed.",
            "Save & exit. In Windows: Device Manager → NIC → Power Management → allow wake.",
            "Prefer a wired Ethernet NIC for reliable WoL; many Wi‑Fi adapters will not wake from S5.",
        ],
    }


def parse_mac_arg(mac: str | None) -> str:
    if mac and _MAC_RE.match(mac.replace("-", ":")):
        return normalize_mac(mac)
    pref = ensure_preferred_mac()
    if not pref:
        raise RuntimeError("No NIC MAC found; plug in Ethernet/Wi‑Fi or set preferred_mac in data/wake_lan.json")
    return pref
