"""Always-on LAN Wake-on-LAN helper for Raspberry Pi, router, or small home server.

Flow: Phone -> Tailscale -> this helper (on LAN) -> UDP magic packet -> Sleeping PC.
Requires ``WOL_HELPER_TOKEN`` environment variable.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import socket
from http.server import BaseHTTPRequestHandler, HTTPServer

TOKEN = os.environ.get("WOL_HELPER_TOKEN", "").strip()
DEFAULT_MAC = os.environ.get("WOL_TARGET_MAC", "").strip()
PORT = int(os.environ.get("WOL_HELPER_PORT", "8766"))


def magic_packet(mac: str) -> bytes:
    cleaned = re.sub(r"[^0-9a-fA-F]", "", mac)
    if len(cleaned) != 12:
        raise ValueError(f"Invalid MAC address: {mac!r}")
    return b"\xff" * 6 + bytes.fromhex(cleaned) * 16


def send_wol(mac: str, broadcast: str = "255.255.255.255", port: int = 9) -> dict:
    pkt = magic_packet(mac)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.sendto(pkt, (broadcast, port))
    return {"ok": True, "mac": mac, "broadcast": broadcast, "port": port}


class Handler(BaseHTTPRequestHandler):
    def _auth(self) -> bool:
        if not TOKEN:
            return False
        got = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        return hmac.compare_digest(got, TOKEN)

    def do_POST(self) -> None:
        if self.path != "/wake":
            self.send_error(404)
            return
        if not self._auth():
            self.send_error(401, "Unauthorized")
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}") if length else {}
        mac = body.get("mac") or DEFAULT_MAC
        broadcast = body.get("broadcast") or "255.255.255.255"
        try:
            res = send_wol(mac, broadcast=broadcast)
            data = json.dumps(res).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            self.send_error(400, str(e))


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("Set WOL_HELPER_TOKEN before starting wol_helper.py")
    HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
