"""Prove offline mode on this PC: try to leave through every channel and check that each try is refused.

    python scripts/verify_offline.py          readable report
    python scripts/verify_offline.py --json   machine-readable report

Exit code 0 means every outbound attempt was refused and loopback still worked. The attempts target reserved
documentation addresses (RFC 5737, RFC 2606), so nothing reaches a real service even if a check fails.
The script turns offline mode on for its own process only and does not change your settings.
"""
from __future__ import annotations

import argparse
import asyncio
import http.server
import json
import os
import platform
import socket
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import net_policy  # noqa: E402

IP, NAME = "192.0.2.1", "buddy-offline-check.example.com"


def _blocked(fn) -> tuple[bool, str]:
    """Refused by the policy itself. A timeout or DNS error is a failure: it means the attempt left the process."""
    try:
        result = fn()
    except BaseException as e:
        seen: BaseException | None = e
        while seen is not None:
            if isinstance(seen, net_policy.OfflineBlocked):
                return True, "refused"
            seen = seen.__cause__ or seen.__context__
        if "Offline mode blocked" in str(e) or "Blocked:" in str(e):
            return True, "refused"
        return False, f"{type(e).__name__}: {e}"
    if isinstance(result, str) and result.startswith("Blocked:"):
        return True, "refused"
    return False, f"not refused: {result!r}"[:200]


def _udp() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.sendto(b"x", (IP, 53))


def _listen() -> None:
    with socket.socket() as s:
        s.bind(("0.0.0.0", 18999))


async def _asyncio_connect() -> None:
    await asyncio.wait_for(asyncio.open_connection(IP, 443), 5)


async def _httpx_async() -> None:
    import httpx

    async with httpx.AsyncClient(timeout=5) as c:
        await c.get(f"https://{IP}/")


def _httpx_sync() -> None:
    import httpx

    httpx.get(f"https://{NAME}/", timeout=5)


def _mcp() -> None:
    import mcp_client

    mcp_client._StdioConn({"command": "npx", "args": ["-y", "x"]})._ensure()


def _pull() -> None:
    import hw_setup

    hw_setup.pull_model("qwen2.5:0.5b")


def _cloud_model() -> None:
    import ollama_client

    ollama_client.post_chat_sync("http://127.0.0.1:9", {"model": "gpt-oss:120b-cloud", "messages": []}, timeout=2)


def _tool(name: str, **args):
    def go() -> str:
        import pc_tools

        return pc_tools._RUN[name](**args)
    return go


CHECKS = [
    ("TCP to an address", lambda: socket.create_connection((IP, 443), 5)),
    ("DNS lookup", lambda: socket.getaddrinfo(NAME, 443)),
    ("UDP packet", _udp),
    ("Listening on the network", _listen),
    ("urllib", lambda: urllib.request.urlopen(f"http://{IP}/", timeout=5)),
    ("httpx", _httpx_sync),
    ("httpx async", lambda: asyncio.run(_httpx_async())),
    ("asyncio", lambda: asyncio.run(_asyncio_connect())),
    ("Tool: web search", _tool("web_search", query="test")),
    ("Tool: read web page", _tool("read_webpage", url=f"https://{NAME}")),
    ("Tool: open a URL", _tool("open_app_or_url", target=f"https://{NAME}/?q=data")),
    ("Tool: PowerShell", _tool("run_powershell", command="exit 0")),
    ("MCP server", _mcp),
    ("Model download", _pull),
    ("Ollama cloud model", _cloud_model),
]


def _loopback() -> tuple[bool, str]:
    server = http.server.HTTPServer(("127.0.0.1", 0), type("H", (http.server.BaseHTTPRequestHandler,), {
        "do_GET": lambda self: (self.send_response(200), self.end_headers()), "log_message": lambda *a: None}))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/", timeout=5) as r:
            return r.status == 200, "works"
    except OSError as e:
        return False, str(e)
    finally:
        server.shutdown()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    tmp = Path(tempfile.mkdtemp(prefix="buddy-offline-"))
    net_policy.AUDIT_FILE = tmp / "network_audit.jsonl"
    configured = net_policy.install()
    net_policy._current = net_policy.NetworkPolicy(True, "Offline self-check.")
    os.environ["NO_PROXY"] = "*"            # a proxy on this PC would be a loopback connection and hide the result

    rows = [{"check": name, "ok": ok, "detail": detail} for name, fn in CHECKS for ok, detail in [_blocked(fn)]]
    ok, detail = _loopback()
    rows.append({"check": "Loopback (local models) still works", "ok": ok, "detail": detail})
    logged = net_policy.AUDIT_FILE.read_text(encoding="utf-8").count("\n") if net_policy.AUDIT_FILE.exists() else 0
    rows.append({"check": "Refusals were recorded", "ok": logged >= 8, "detail": f"{logged} entries"})
    passed = sum(r["ok"] for r in rows)
    report = {"passed": passed, "total": len(rows), "python": platform.python_version(), "os": platform.platform(),
              "this_pc": {"offline": configured.offline, "managed": configured.managed, "reason": configured.reason,
                          "admin_policy": str(net_policy.ADMIN_POLICY_FILE)},
              "checks": rows,
              "not_covered": "Ollama and programs you start yourself are separate processes. Use a firewall rule for those."}
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for r in rows:
            print(f"{'PASS' if r['ok'] else 'FAIL'}  {r['check']}: {r['detail']}")
        print(f"\n{passed}/{len(rows)} checks passed. Your saved setting on this PC: "
              f"{'offline' if configured.offline else 'online'}{' (managed)' if configured.managed else ''}.")
        print(report["not_covered"])
    return 0 if passed == len(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
