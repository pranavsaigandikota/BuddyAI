"""Model Context Protocol (MCP) client for Buddy agents: stdio and HTTP servers.

Servers are saved in data/mcp_servers.json. Any enabled server's tools are exposed to agents alongside
the built-in PC and web tools, namespaced as mcp__<server_id>__<tool_name>.
"""
from __future__ import annotations

import collections
import functools
import json
import os
import re
import shlex
import shutil
import ssl
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx

import net_policy
from config import DATA_DIR

MCP_FILE = DATA_DIR / "mcp_servers.json"
PROTOCOL_VERSION = "2024-11-05"


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (name or "server").lower()).strip("_")
    return s or "server"


def _load_servers() -> list[dict]:
    if not MCP_FILE.exists():
        return []
    try:
        data = json.loads(MCP_FILE.read_text(encoding="utf-8"))
        return data.get("servers", []) if isinstance(data, dict) else []
    except Exception:
        return []


def _save_servers(servers: list[dict]) -> None:
    MCP_FILE.parent.mkdir(parents=True, exist_ok=True)
    MCP_FILE.write_text(json.dumps({"servers": servers}, indent=2, ensure_ascii=False), encoding="utf-8")


@functools.cache
def _node_has_system_ca() -> bool:
    """--use-system-ca exists from Node 22.15; older Node refuses to start with it."""
    node = shutil.which("node")
    if not node:
        return False
    try:
        out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        major, minor = (int(x) for x in out.strip().lstrip("v").split(".")[:2])
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    return (major, minor) >= (22, 15)


class _StdioConn:
    """One persistent stdio MCP server subprocess."""

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.proc: subprocess.Popen | None = None
        self._stderr: collections.deque = collections.deque(maxlen=20)
        self._lock = threading.Lock()
        self._id = 0

    def _ensure(self) -> subprocess.Popen:
        blocked = net_policy.refuse_program(f"the MCP server '{self.cfg.get('name') or self.cfg['command']}'")
        if blocked:
            self.close()                       # one started before offline mode was turned on
            raise RuntimeError(blocked)
        if self.proc is not None and self.proc.poll() is None:
            return self.proc
        # Windows can't launch npx/uvx shims by bare name without a shell, so resolve the full path.
        cmd = [shutil.which(self.cfg["command"]) or self.cfg["command"], *(self.cfg.get("args") or [])]
        env = dict(os.environ)
        # Trust the OS certificate store so first-run downloads work behind antivirus HTTPS scanning.
        env.setdefault("UV_SYSTEM_CERTS", "1")
        env.setdefault("UV_NATIVE_TLS", "1")
        if _node_has_system_ca():
            env["NODE_OPTIONS"] = (env.get("NODE_OPTIONS", "") + " --use-system-ca").strip()
        for k, v in (self.cfg.get("env") or {}).items():
            env[str(k)] = str(v)
        self.proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._stderr = collections.deque(maxlen=20)
        threading.Thread(target=self._drain_stderr, args=(self.proc, self._stderr), daemon=True).start()
        # The first launch of an npx/uvx server downloads it, which can take minutes.
        self._rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "Buddy", "version": "1.0"},
        }, timeout=180.0)
        self._notify("notifications/initialized", {})
        return self.proc

    @staticmethod
    def _drain_stderr(proc: subprocess.Popen, tail: collections.deque) -> None:
        for line in proc.stderr:
            if line.strip():
                tail.append(line.strip())

    def _notify(self, method: str, params: dict) -> None:
        assert self.proc and self.proc.stdin
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()

    def _rpc(self, method: str, params: dict, timeout: float = 30.0) -> Any:
        assert self.proc and self.proc.stdin and self.proc.stdout
        self._id += 1
        req_id = self._id
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()
        result: dict[str, Any] = {}
        err: list[str] = []

        def reader() -> None:
            assert self.proc and self.proc.stdout
            while True:
                line = self.proc.stdout.readline()
                if not line:
                    time.sleep(0.2)
                    reason = next((ln for ln in reversed(self._stderr) if "error" in ln.lower()), "")
                    err.append(f"Server stopped: {reason or (self._stderr[-1] if self._stderr else 'no output')}"[:300])
                    return
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("id") == req_id:
                    result["msg"] = msg
                    return

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            self.close()
            raise TimeoutError(f"MCP server timed out on {method}")
        if err:
            self.close()
            raise RuntimeError(err[0])
        msg = result["msg"]
        if "error" in msg:
            raise RuntimeError(msg["error"].get("message", str(msg["error"])))
        return msg.get("result")

    def request(self, method: str, params: dict, timeout: float = 30.0) -> Any:
        with self._lock:
            self._ensure()
            return self._rpc(method, params, timeout=timeout)

    def close(self) -> None:
        if self.proc is not None:
            try:
                self.proc.terminate()
            except Exception:
                pass
            self.proc = None


class _HttpConn:
    """Streamable HTTP MCP server client."""

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self._lock = threading.Lock()
        self._id = 0
        self._session_id: str | None = None
        self._initialized = False

    def _post(self, payload: dict, timeout: float = 30.0) -> dict | None:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        for k, v in (self.cfg.get("headers") or {}).items():
            headers[str(k)] = str(v)
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        with httpx.Client(verify=ssl.create_default_context(), timeout=timeout, follow_redirects=not bool(self.cfg.get("headers"))) as c:
            r = c.post(self.cfg["url"], json=payload, headers=headers)
        if r.is_redirect and self.cfg.get("headers"):
            raise RuntimeError("MCP server redirected an authenticated request. Verify its configured URL.")
        if r.status_code >= 400:
            if r.status_code in (401, 403):
                raise RuntimeError(f"HTTP {r.status_code}: access denied. Check the token and permissions.")
            raise RuntimeError(f"HTTP {r.status_code}: MCP server rejected the request.")
        sid = r.headers.get("mcp-session-id")
        if sid:
            self._session_id = sid
        if not r.text.strip():
            return None
        ct = r.headers.get("content-type", "")
        if "event-stream" in ct:
            for line in r.text.splitlines():
                if line.startswith("data:"):
                    chunk = line[5:].strip()
                    if chunk.startswith("{"):
                        return json.loads(chunk)
            return None
        return r.json()

    def request(self, method: str, params: dict, timeout: float = 30.0) -> Any:
        with self._lock:
            if not self._initialized:
                self._id += 1
                self._post({
                    "jsonrpc": "2.0", "id": self._id, "method": "initialize",
                    "params": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                               "clientInfo": {"name": "Buddy", "version": "1.0"}},
                }, timeout=timeout)
                try:
                    self._post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}, timeout=5.0)
                except Exception:
                    pass
                self._initialized = True
            self._id += 1
            msg = self._post({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}, timeout=timeout)
            if not msg:
                return {}
            if "error" in msg:
                raise RuntimeError(msg["error"].get("message", str(msg["error"])))
            return msg.get("result")

    def close(self) -> None:
        self._initialized = False
        self._session_id = None


class McpManager:
    """Manages all configured MCP servers, caches their tool lists, and routes tool calls."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conns: dict[str, _StdioConn | _HttpConn] = {}
        self._tools: dict[str, list[dict]] = {}
        self._errors: dict[str, str] = {}

    def list_servers(self) -> list[dict]:
        return _load_servers()

    def add_server(self, cfg: dict) -> dict:
        servers = _load_servers()
        base = _slug(cfg.get("id") or cfg.get("name") or "server")
        existing = {s["id"] for s in servers}
        sid, n = base, 2
        while sid in existing:
            sid = f"{base}_{n}"
            n += 1
        entry = {
            "id": sid,
            "name": cfg.get("name") or sid,
            "transport": cfg.get("transport", "stdio"),
            "enabled": cfg.get("enabled", True),
        }
        if cfg.get("catalog"):
            entry["catalog"] = cfg["catalog"]
        if entry["transport"] == "http":
            entry["url"] = (cfg.get("url") or "").strip()
            if cfg.get("headers"):
                entry["headers"] = cfg["headers"]
        else:
            entry["command"] = (cfg.get("command") or "").strip()
            entry["args"] = list(cfg.get("args") or [])
            if cfg.get("env"):
                entry["env"] = cfg["env"]
        servers.append(entry)
        _save_servers(servers)
        return entry

    def import_json(self, raw: str) -> list[dict]:
        """Import standard {"mcpServers": {name: {command, args, env} | {url, headers}}} JSON."""
        data = json.loads(raw)
        mapping = data.get("mcpServers", data) if isinstance(data, dict) else {}
        added = []
        for name, spec in mapping.items():
            if not isinstance(spec, dict):
                continue
            if spec.get("url"):
                added.append(self.add_server({"name": name, "transport": "http", "url": spec["url"],
                                              "headers": spec.get("headers") or {}}))
            elif spec.get("command"):
                added.append(self.add_server({"name": name, "transport": "stdio", "command": spec["command"],
                                              "args": spec.get("args") or [], "env": spec.get("env") or {}}))
        return added

    def set_enabled(self, sid: str, enabled: bool) -> None:
        servers = _load_servers()
        for s in servers:
            if s["id"] == sid:
                s["enabled"] = enabled
        _save_servers(servers)
        if not enabled:
            self._drop(sid)

    def remove_server(self, sid: str) -> None:
        servers = [s for s in _load_servers() if s["id"] != sid]
        _save_servers(servers)
        self._drop(sid)

    def _drop(self, sid: str) -> None:
        with self._lock:
            conn = self._conns.pop(sid, None)
            self._tools.pop(sid, None)
            self._errors.pop(sid, None)
        if conn:
            conn.close()

    def _conn_for(self, cfg: dict) -> _StdioConn | _HttpConn:
        sid = cfg["id"]
        with self._lock:
            if sid not in self._conns:
                self._conns[sid] = _HttpConn(cfg) if cfg.get("transport") == "http" else _StdioConn(cfg)
            return self._conns[sid]

    def refresh(self, sid: str) -> tuple[list[dict], str]:
        cfg = next((s for s in _load_servers() if s["id"] == sid), None)
        if not cfg:
            return [], "Not found"
        self._drop(sid)
        try:
            conn = self._conn_for(cfg)
            res = conn.request("tools/list", {}, timeout=25.0) or {}
            tools = res.get("tools") or []
            with self._lock:
                self._tools[sid] = tools
                self._errors.pop(sid, None)
            return tools, ""
        except Exception as e:
            err = str(e)
            with self._lock:
                self._errors[sid] = err
                self._tools.pop(sid, None)
            return [], err

    def server_status(self, sid: str) -> tuple[int, str]:
        with self._lock:
            if sid in self._errors:
                return 0, self._errors[sid]
            if sid in self._tools:
                return len(self._tools[sid]), ""
            return -1, ""

    def ollama_tools(self) -> list[dict]:
        """All tools from enabled MCP servers, formatted for Ollama's tools parameter."""
        out: list[dict] = []
        for cfg in _load_servers():
            if not cfg.get("enabled", True):
                continue
            sid = cfg["id"]
            with self._lock:
                cached = self._tools.get(sid)
                had_err = sid in self._errors
            if cached is None and not had_err:
                cached, _ = self.refresh(sid)
            for t in cached or []:
                tname = t.get("name")
                if not tname:
                    continue
                schema = t.get("inputSchema") or {"type": "object", "properties": {}}
                out.append({
                    "type": "function",
                    "function": {
                        "name": f"mcp__{sid}__{tname}",
                        "description": f"[{cfg['name']}] {t.get('description') or tname}",
                        "parameters": schema,
                    },
                })
        return out

    def call_tool(
        self,
        full_name: str,
        args: dict,
        *,
        user_text: str = "",
        approve_cb=None,
        _via_gate: bool = False,
    ) -> str:
        from safety_gate import Provenance, classify_risk, gate

        parts = full_name.split("__", 2)
        if len(parts) != 3 or parts[0] != "mcp":
            return f"Unknown MCP tool {full_name}."
        sid, tname = parts[1], parts[2]
        cfg = next((s for s in _load_servers() if s["id"] == sid and s.get("enabled", True)), None)
        if not cfg:
            return f"MCP server '{sid}' is not enabled."
        if not _via_gate:
            cached = gate.check_duplicate(full_name, args or {})
            if cached is not None:
                return cached
            allowed, reason, approved_by = gate.authorize_sync(
                full_name, args or {}, user_text=user_text or "mcp_call", approve_cb=approve_cb, source="mcp"
            )
            if not allowed:
                return reason
        try:
            res = self._conn_for(cfg).request("tools/call", {"name": tname, "arguments": args or {}}, timeout=60.0) or {}
            content = res.get("content") or []
            texts = []
            for item in content:
                if isinstance(item, dict):
                    if item.get("type") == "text":
                        texts.append(str(item.get("text", "")))
                    else:
                        texts.append(json.dumps(item, ensure_ascii=False))
                else:
                    texts.append(str(item))
            out = "\n".join(texts).strip() or json.dumps(res, ensure_ascii=False)
            out = out[:14000]
            gate.camel.scan_untrusted(out, Provenance.UNTRUSTED_TOOL, full_name)
            if not _via_gate:
                gate.record_receipt(full_name, args or {}, out)
                gate.store.log_run(
                    turn_id="", tool=full_name, args=args or {}, risk_tier=classify_risk(full_name, args),
                    decision="allowed", approved_by="mcp_gate", status="ok", verified=True,
                    duration_ms=0.0, result_preview=out,
                )
            return out
        except Exception as e:
            return f"MCP tool {tname} failed: {e}"


manager = McpManager()


def parse_command_line(line: str) -> tuple[str, list[str]]:
    parts = shlex.split(line, posix=False)
    if not parts:
        return "", []
    cleaned = [p.strip('"') for p in parts]
    return cleaned[0], cleaned[1:]
