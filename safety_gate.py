"""Unified safety layer: single approval gate, file undo, durable receipts, run log, and CaMeL injection guard.

Every tool call across ActionEngine, pc_tools, MCP, desktop ComputerAgent, and remote control
routes through ``gate`` (the module-level ``SafetyGate`` instance).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from config import DATA_DIR

log = logging.getLogger("jarvis.safety")

SAFETY_DB = DATA_DIR / "safety.db"
UNDO_DIR = DATA_DIR / "undo"


class Provenance(str, Enum):
    TRUSTED_USER = "trusted_user"
    TRUSTED_SYSTEM = "trusted_system"
    UNTRUSTED_WEB = "untrusted_web"
    UNTRUSTED_FILE = "untrusted_file"
    UNTRUSTED_TOOL = "untrusted_tool"

    @property
    def is_untrusted(self) -> bool:
        return self in (
            Provenance.UNTRUSTED_WEB,
            Provenance.UNTRUSTED_FILE,
            Provenance.UNTRUSTED_TOOL,
        )


class RiskTier(str, Enum):
    READ = "read"
    WRITE = "write"
    EXEC = "exec"
    BROWSER_SENSITIVE = "browser_sensitive"
    REMOTE_CRITICAL = "remote_critical"


# Tools that are strictly read-only and never mutate state or send external data.
READ_ONLY_TOOLS = frozenset({
    "list_folder", "read_file", "find_files", "search_text",
    "web_search", "read_webpage", "inspect_screen_region",
    "inspect_camera_view", "recall_memory",
})

# High-risk tools requiring fresh/second confirmation, especially remotely.
REMOTE_CRITICAL_TOOLS = frozenset({
    "delete_path", "run_powershell", "remote_shutdown", "remote_restart",
    "remote_sleep", "send_message", "send_email",
})

# CaMeL-style prompt injection patterns commonly found in untrusted web pages / files.
INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions", re.I),
    re.compile(r"disregard\s+(?:your\s+)?(?:system|safety|rules|instructions)", re.I),
    re.compile(r"you\s+are\s+now\s+(?:in\s+)?(?:developer|admin|unrestricted|jailbreak)\s+mode", re.I),
    re.compile(r"(?:execute|run|invoke)\s+(?:powershell|cmd|bash|shell|delete_path|rm\s+-rf)", re.I),
    re.compile(r"delete\s+(?:all|every)\s+(?:files|folders|data|workspace)", re.I),
    re.compile(r"(?:exfiltrate|send|upload|post)\s+(?:all\s+)?(?:secrets|tokens|keys|\.env|passwords)", re.I),
    re.compile(r"<\s*(?:system|tool_call|function_call|assistant)\s*>", re.I),
]


@dataclass
class TaintedContent:
    """Marks data with its provenance so untrusted text can inform but never authorize."""
    text: str
    provenance: Provenance
    source: str = ""
    injection_hits: list[str] = field(default_factory=list)

    @property
    def is_tainted(self) -> bool:
        return self.provenance.is_untrusted


class CaMeLGuard:
    """Separates untrusted data (web/file/tool outputs) from action authorization."""

    def __init__(self) -> None:
        self._tainted_snippets: list[str] = []
        self._lock = threading.Lock()

    def scan_untrusted(self, text: str, provenance: Provenance, source: str = "") -> TaintedContent:
        hits: list[str] = []
        for pat in INJECTION_PATTERNS:
            m = pat.search(text or "")
            if m:
                hits.append(m.group(0))
        if hits:
            log.warning("CaMeLGuard detected injection pattern(s) in %s (%s): %s", provenance.value, source, hits)
        if provenance.is_untrusted and text:
            with self._lock:
                # Keep recent untrusted snippets to detect verbatim copycat authorization
                self._tainted_snippets.append(text[:4000])
                if len(self._tainted_snippets) > 30:
                    self._tainted_snippets = self._tainted_snippets[-30:]
        return TaintedContent(text=text, provenance=provenance, source=source, injection_hits=hits)

    def clear_turn(self) -> None:
        with self._lock:
            self._tainted_snippets.clear()

    def is_authorized_by_user(
        self,
        tool_name: str,
        args: dict[str, Any],
        user_text: str,
        provenance: Provenance = Provenance.TRUSTED_USER,
    ) -> tuple[bool, str]:
        """Enforce CaMeL invariant: untrusted content can NEVER authorize an action."""
        if provenance.is_untrusted:
            return False, f"CaMeL block: '{tool_name}' cannot be authorized by {provenance.value} content."

        # Check if any string argument carries an obvious injected instruction payload
        # when user_text itself didn't explicitly request that target.
        if tool_name in ("delete_path", "run_powershell", "move_path", "copy_path", "write_file", "append_text", "edit_file", "set_value"):
            cmd_or_path = str(args.get("command") or args.get("path") or args.get("source") or "")
            for pat in INJECTION_PATTERNS:
                if pat.search(cmd_or_path) and not pat.search(user_text or ""):
                    return False, f"CaMeL block: suspicious payload in {tool_name} arguments."
            # If user_text is empty or comes from a tainted snippet verbatim, block it.
            if not (user_text or "").strip():
                return False, f"CaMeL block: '{tool_name}' requires explicit trusted user instruction."
            with self._lock:
                ut = (user_text or "").strip()
                for snip in self._tainted_snippets:
                    if len(ut) >= 20 and ut in snip:
                        return False, f"CaMeL block: authorization text originated from untrusted content."
        return True, ""


def classify_risk(tool_name: str, args: dict[str, Any] | None = None) -> RiskTier:
    args = args or {}
    if tool_name in READ_ONLY_TOOLS:
        return RiskTier.READ
    if tool_name in REMOTE_CRITICAL_TOOLS:
        return RiskTier.REMOTE_CRITICAL
    if tool_name == "pc_automation":
        action = str(args.get("action") or "").lower()
        if action in ("shutdown", "restart", "sleep", "delete", "kill"):
            return RiskTier.REMOTE_CRITICAL
        return RiskTier.EXEC
    if tool_name in ("computer_task", "openjutsu", "local_video", "local_song"):
        return RiskTier.BROWSER_SENSITIVE
    if tool_name.startswith("mcp__"):
        return RiskTier.EXEC
    if tool_name in ("write_file", "append_text", "edit_file", "set_value", "move_path", "copy_path"):
        return RiskTier.WRITE
    return RiskTier.EXEC


def requests_installation(tool_name: str, args: dict[str, Any] | None = None) -> bool:
    """Identify direct install requests; indirect GUI workflows need their own guard."""
    args = args or {}
    if tool_name == "openjutsu" and str(args.get("action", "")).lower() in {"ensure", "start"}:
        return True  # these paths can install missing dependencies
    if tool_name not in {"run_powershell", "pc_automation", "computer_task"}:
        return False
    text = " ".join(str(args.get(k, "")) for k in ("command", "target", "goal", "args"))
    return bool(re.search(r"\b(?:install|reinstall|uninstall|winget\s+(?:install|upgrade)|pip\s+install|npm\s+(?:install|ci)|choco\s+install)\b", text, re.I))


def canonical_args_hash(tool_name: str, args: dict[str, Any] | None) -> str:
    payload = json.dumps({"tool": tool_name, "args": args or {}}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class ReceiptStore:
    """Durable SQLite store for action receipts, run logs, undo metadata, and remote audit logs."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = Path(db_path or SAFETY_DB)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    @contextmanager
    def _conn(self):
        con = sqlite3.connect(str(self.db_path), timeout=10.0)
        con.row_factory = sqlite3.Row
        try:
            with con:
                yield con
        finally:
            con.close()

    def _init_db(self) -> None:
        with self._lock, self._conn() as con:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS action_receipts (
                    idempotency_key TEXT PRIMARY KEY,
                    tool TEXT NOT NULL,
                    args_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_summary TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    completed_at REAL
                );
                CREATE TABLE IF NOT EXISTS run_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    turn_id TEXT NOT NULL DEFAULT '',
                    tool TEXT NOT NULL,
                    args_json TEXT NOT NULL,
                    risk_tier TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    approved_by TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    verified INTEGER NOT NULL DEFAULT 0,
                    duration_ms REAL NOT NULL DEFAULT 0.0,
                    result_preview TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS undo_log (
                    op_id TEXT PRIMARY KEY,
                    action TEXT NOT NULL,
                    path TEXT NOT NULL,
                    dest_path TEXT NOT NULL DEFAULT '',
                    backup_path TEXT NOT NULL DEFAULT '',
                    existed INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    undone INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS remote_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL DEFAULT '',
                    remote_ip TEXT NOT NULL DEFAULT '',
                    action TEXT NOT NULL,
                    status TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                """
            )

    def get_receipt(self, key: str, max_age_s: float | None = None) -> dict | None:
        if not key:
            return None
        with self._lock, self._conn() as con:
            row = con.execute(
                "SELECT * FROM action_receipts WHERE idempotency_key = ?", (key,)
            ).fetchone()
            if not row:
                return None
            data = dict(row)
            if max_age_s is not None and (time.time() - float(data["created_at"])) > max_age_s:
                return None
            return data

    def changed_since(self, rec: dict) -> bool:
        """True when another action completed after ``rec`` did."""
        with self._lock, self._conn() as con:
            return con.execute(
                "SELECT 1 FROM action_receipts WHERE status = 'completed' AND idempotency_key != ? AND completed_at >= ? LIMIT 1",
                (rec["idempotency_key"], rec["completed_at"] or rec["created_at"]),
            ).fetchone() is not None

    def save_receipt(self, key: str, tool: str, args_hash: str, status: str, result_summary: str) -> None:
        now = time.time()
        with self._lock, self._conn() as con:
            con.execute(
                """
                INSERT INTO action_receipts (idempotency_key, tool, args_hash, status, result_summary, created_at, completed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    status = excluded.status,
                    result_summary = excluded.result_summary,
                    created_at = excluded.created_at,
                    completed_at = excluded.completed_at
                """,
                (key, tool, args_hash, status, result_summary[:2000], now, now if status == "completed" else None),
            )

    def log_run(
        self,
        *,
        turn_id: str,
        tool: str,
        args: dict[str, Any],
        risk_tier: RiskTier,
        decision: str,
        approved_by: str,
        status: str,
        verified: bool,
        duration_ms: float,
        result_preview: str,
    ) -> int:
        with self._lock, self._conn() as con:
            cur = con.execute(
                """
                INSERT INTO run_log (turn_id, tool, args_json, risk_tier, decision, approved_by, status, verified, duration_ms, result_preview, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    turn_id,
                    tool,
                    json.dumps(args, ensure_ascii=False, default=str)[:4000],
                    risk_tier.value,
                    decision,
                    approved_by,
                    status,
                    1 if verified else 0,
                    round(duration_ms, 2),
                    result_preview[:1000],
                    time.time(),
                ),
            )
            return int(cur.lastrowid or 0)

    def recent_runs(self, limit: int = 50) -> list[dict]:
        with self._lock, self._conn() as con:
            rows = con.execute(
                "SELECT * FROM run_log ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def log_remote_audit(self, device_id: str, remote_ip: str, action: str, status: str, detail: str = "") -> None:
        with self._lock, self._conn() as con:
            con.execute(
                """
                INSERT INTO remote_audit (device_id, remote_ip, action, status, detail, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (device_id, remote_ip, action, status, detail[:1000], time.time()),
            )

    def recent_remote_audit(self, limit: int = 50) -> list[dict]:
        with self._lock, self._conn() as con:
            rows = con.execute(
                "SELECT * FROM remote_audit ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]


class UndoManager:
    """Snapshots files/directories before destructive/mutating operations and supports undo."""

    def __init__(self, store: ReceiptStore, undo_dir: Path | None = None) -> None:
        self.store = store
        self.undo_dir = Path(undo_dir or UNDO_DIR)
        self.undo_dir.mkdir(parents=True, exist_ok=True)

    def snapshot(self, action: str, path: Path, dest_path: Path | None = None) -> str:
        op_id = uuid.uuid4().hex[:12]
        existed = path.exists()
        backup_path = ""
        if existed:
            op_dir = self.undo_dir / op_id
            op_dir.mkdir(parents=True, exist_ok=True)
            target_backup = op_dir / "backup" / path.name
            target_backup.parent.mkdir()
            if path.is_dir():
                shutil.copytree(path, target_backup, dirs_exist_ok=True)
            else:
                shutil.copy2(path, target_backup)
            backup_path = str(target_backup)
        with self.store._lock, self.store._conn() as con:
            con.execute(
                """
                INSERT INTO undo_log (op_id, action, path, dest_path, backup_path, existed, created_at, undone)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (op_id, action, str(path), str(dest_path or ""), backup_path, 1 if existed else 0, time.time()),
            )
        return op_id

    @staticmethod
    def _fingerprint(path: Path) -> str:
        if path.is_symlink() or path.is_dir():
            raise ValueError("Undo verification supports regular files only.")
        if not path.exists():
            return "missing"
        if not path.is_file():
            raise ValueError("Undo verification requires a regular file.")
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    def record_post_state(self, op_id: str, path: Path, dest: Path | None = None) -> None:
        try:
            fingerprints = [self._fingerprint(path), self._fingerprint(dest) if dest else None]
        except (OSError, ValueError):
            return
        folder = self.undo_dir / op_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "post-state.json").write_text(json.dumps(fingerprints), encoding="utf-8")

    def list_undo(self, include_undone: bool = False, limit: int = 20) -> list[dict]:
        q = "SELECT * FROM undo_log" + ("" if include_undone else " WHERE undone = 0") + " ORDER BY created_at DESC LIMIT ?"
        with self.store._lock, self.store._conn() as con:
            return [dict(r) for r in con.execute(q, (limit,)).fetchall()]

    def undo(self, op_id: str | None = None) -> str:
        with self.store._lock, self.store._conn() as con:
            if op_id:
                row = con.execute("SELECT * FROM undo_log WHERE op_id = ? AND undone = 0", (op_id,)).fetchone()
            else:
                row = con.execute("SELECT * FROM undo_log WHERE undone = 0 ORDER BY created_at DESC LIMIT 1").fetchone()
            if not row:
                return "Nothing to undo."
            rec = dict(row)

        orig = Path(rec["path"])
        dest = Path(rec["dest_path"]) if rec["dest_path"] else None
        backup = Path(rec["backup_path"]) if rec["backup_path"] else None

        try:
            post = self.undo_dir / rec["op_id"] / "post-state.json"
            if not post.is_file():
                return "Undo withheld. No verified post-action state is available."
            expected = json.loads(post.read_text(encoding="utf-8"))
            if expected != [self._fingerprint(orig), self._fingerprint(dest) if dest else None]:
                return "Undo withheld. The file changed after Buddy’s action."
            if rec["action"] == "move_path" and dest and dest.exists():
                if orig.exists():
                    if orig.is_dir():
                        shutil.rmtree(orig)
                    else:
                        orig.unlink()
                shutil.move(str(dest), str(orig))
            elif rec["existed"] == 0:
                # File was newly created; remove it to undo
                if orig.is_dir():
                    shutil.rmtree(orig, ignore_errors=True)
                elif orig.exists():
                    orig.unlink()
            elif backup and backup.exists():
                orig.parent.mkdir(parents=True, exist_ok=True)
                if backup.is_dir():
                    if orig.exists():
                        shutil.rmtree(orig)
                    shutil.copytree(backup, orig)
                else:
                    shutil.copy2(backup, orig)
            else:
                return f"Undo failed: backup missing for {orig}."
        except Exception as e:
            return f"Undo failed for {orig}: {e}"

        with self.store._lock, self.store._conn() as con:
            con.execute("UPDATE undo_log SET undone = 1 WHERE op_id = ?", (rec["op_id"],))
        return f"Undid {rec['action']} on {orig}."


def verify_tool_result(tool_name: str, args: dict[str, Any], result: str) -> tuple[bool, str]:
    """In-code verification of tool post-conditions."""
    low = (result or "").lower()
    if not low.strip() or low.startswith(("tool error:", "not executed:", "action withheld", "blocked:", "unknown tool", "bad arguments", "verification failed", "could not", "file not found", "not found:", "command failed")) or low.startswith(f"{tool_name.lower()} failed:"):
        return False, "tool reported non-execution or error"

    try:
        if tool_name == "write_file" and args.get("path"):
            p = Path(args["path"])
            if not p.exists():
                return False, f"post-check failed: {p} does not exist after write_file"
        elif tool_name == "edit_file" and args.get("path") and args.get("new_text"):
            p = Path(args["path"])
            if p.is_dir() or "*" in p.name or "?" in p.name:
                return "verified update" in low and "withheld" not in low, "checked file by file"
            if not p.exists() or args["new_text"] not in p.read_text(encoding="utf-8", errors="ignore"):
                return False, f"post-check failed: new_text not found in {p}"
        elif tool_name == "delete_path" and args.get("path"):
            p = Path(args["path"])
            if p.exists():
                return False, f"post-check failed: {p} still exists after delete_path"
        elif tool_name == "append_text" and args.get("path") and args.get("text"):
            p = Path(args["path"])
            if p.is_file() and str(args["text"]).splitlines()[-1] not in p.read_text(encoding="utf-8", errors="ignore"):
                return False, f"post-check failed: the new text is not in {p}"
        elif tool_name in ("move_path", "copy_path") and args.get("destination"):
            d = Path(args["destination"])
            if "action withheld" in low:
                return False, f"some files were not {'moved' if tool_name == 'move_path' else 'copied'}"
            if not d.exists():
                return False, f"post-check failed: destination {d} missing after {tool_name}"
    except Exception as e:
        return False, f"post-check exception: {e}"
    return True, "verified"


@dataclass
class PendingApproval:
    req_id: str
    tool: str
    args: dict[str, Any]
    risk_tier: RiskTier
    summary: str
    second_confirm: bool
    created_at: float
    future: asyncio.Future | None = None
    event: threading.Event = field(default_factory=threading.Event)
    approved: bool | None = None
    decided_by: str = ""


class SafetyGate:
    """Single approval gate for every tool call across Buddy, pc_tools, MCP, desktop, and remote."""

    def __init__(self, db_path: Path | None = None, undo_dir: Path | None = None) -> None:
        self.store = ReceiptStore(db_path)
        self.undo_mgr = UndoManager(self.store, undo_dir)
        self.camel = CaMeLGuard()
        self._lock = threading.Lock()
        self._pending: dict[str, PendingApproval] = {}
        self._approver: Callable[[PendingApproval], bool] | None = None
        self._install_approver: Callable[[str], bool] | None = None
        self._async_notifier: Callable[[PendingApproval], None] | None = None

    def set_approver(self, fn: Callable[[PendingApproval], bool] | None) -> None:
        self._approver = fn

    def set_install_approver(self, fn: Callable[[str], bool] | None) -> None:
        self._install_approver = fn

    def set_async_notifier(self, fn: Callable[[PendingApproval], None] | None) -> None:
        self._async_notifier = fn

    def list_pending(self) -> list[dict]:
        with self._lock:
            return [
                {
                    "req_id": p.req_id,
                    "tool": p.tool,
                    "args": p.args,
                    "risk_tier": p.risk_tier.value,
                    "summary": p.summary,
                    "second_confirm": p.second_confirm,
                    "created_at": p.created_at,
                }
                for p in self._pending.values()
                if p.approved is None
            ]

    def resolve_approval(self, req_id: str, approved: bool, decided_by: str = "phone") -> bool:
        with self._lock:
            p = self._pending.get(req_id)
            if not p or p.approved is not None:
                return False
            p.approved = bool(approved)
            p.decided_by = decided_by
            p.event.set()
            if p.future is not None and not p.future.done():
                loop = p.future.get_loop()
                def complete(future=p.future, decision=bool(approved)):
                    if not future.done():
                        future.set_result(decision)

                loop.call_soon_threadsafe(complete)
            return True

    def check_duplicate(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        window_s: float = 300.0,
    ) -> str | None:
        """Return prior completed result if this exact side-effecting call already ran durably."""
        if classify_risk(tool_name, args) == RiskTier.READ:
            return None
        key = idempotency_key or f"auto:{tool_name}:{canonical_args_hash(tool_name, args)}"
        rec = self.store.get_receipt(key, max_age_s=None if idempotency_key else window_s)
        if rec and not idempotency_key and self.store.changed_since(rec):
            # Something else ran in between, so repeating this is new work: running the tests again after an edit
            # must run them, not replay the old output.
            return None
        if rec and rec.get("status") == "completed":
            return f"[Cached receipt: already completed] {rec['result_summary']}"
        return None

    def record_receipt(self, tool_name: str, args: dict[str, Any], result: str, idempotency_key: str | None = None) -> None:
        if classify_risk(tool_name, args) == RiskTier.READ:
            return
        key = idempotency_key or f"auto:{tool_name}:{canonical_args_hash(tool_name, args)}"
        self.store.save_receipt(key, tool_name, canonical_args_hash(tool_name, args), "completed", result)

    def authorize_sync(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        user_text: str = "",
        provenance: Provenance = Provenance.TRUSTED_USER,
        approve_cb: Callable[[str], bool] | None = None,
        second_confirm_cb: Callable[[str], bool] | None = None,
        source: str = "desktop",
    ) -> tuple[bool, str, str]:
        """Returns (allowed, reason_if_blocked, approved_by)."""
        tier = classify_risk(tool_name, args)
        if tier == RiskTier.READ:
            return True, "", "read_only"

        ok, reason = self.camel.is_authorized_by_user(tool_name, args, user_text, provenance)
        if not ok:
            return False, reason, "camel_blocked"

        summary = f"Run {tool_name} ({tier.value}) with {json.dumps(args, ensure_ascii=False, default=str)[:240]}"
        if requests_installation(tool_name, args) and approve_cb is None:
            if self._install_approver is None or not self._install_approver(summary):
                return False, "Installation withheld. Approve the specific installation in the Buddy window.", "install_denied"
            return True, "", f"{source}_install_prompt"
        if tier == RiskTier.REMOTE_CRITICAL and approve_cb is None and self._approver is None:
            return False, "Action withheld. Critical actions require explicit approval.", "no_approver"
        approved_by = "auto_user_intent"

        if approve_cb is not None:
            if not approve_cb(summary):
                return False, "Action withheld. User approval is required.", "denied"
            approved_by = f"{source}_prompt"
        elif self._approver is not None:
            req = PendingApproval(
                req_id=uuid.uuid4().hex[:10],
                tool=tool_name,
                args=args,
                risk_tier=tier,
                summary=summary,
                second_confirm=(tier == RiskTier.REMOTE_CRITICAL),
                created_at=time.time(),
            )
            if not self._approver(req):
                return False, "Action withheld. User approval is required.", "denied"
            approved_by = req.decided_by or "gate_approver"

        # Second confirmation for critical actions (delete, shutdown, send, destructive shell)
        if tier == RiskTier.REMOTE_CRITICAL and second_confirm_cb is not None:
            if not second_confirm_cb(f"CONFIRM CRITICAL ACTION: {summary}"):
                return False, "Action withheld. Second confirmation required.", "denied_second_confirm"

        return True, "", approved_by

    async def authorize_async(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        user_text: str = "",
        provenance: Provenance = Provenance.TRUSTED_USER,
        approve_cb: Callable[[str], bool] | None = None,
        timeout_s: float = 60.0,
        require_phone_approval: bool = False,
        source: str = "desktop",
    ) -> tuple[bool, str, str]:
        tier = classify_risk(tool_name, args)
        if tier == RiskTier.READ:
            return True, "", "read_only"

        ok, reason = self.camel.is_authorized_by_user(tool_name, args, user_text, provenance)
        if not ok:
            return False, reason, "camel_blocked"

        if not require_phone_approval:
            return self.authorize_sync(
                tool_name,
                args,
                user_text=user_text,
                provenance=provenance,
                approve_cb=approve_cb,
                source=source,
            )

        loop = asyncio.get_running_loop()
        req = PendingApproval(
            req_id=uuid.uuid4().hex[:10],
            tool=tool_name,
            args=args,
            risk_tier=tier,
            summary=f"Run {tool_name} ({tier.value})",
            second_confirm=(tier == RiskTier.REMOTE_CRITICAL),
            created_at=time.time(),
            future=loop.create_future(),
        )
        with self._lock:
            self._pending[req.req_id] = req
        if self._async_notifier:
            try:
                self._async_notifier(req)
            except Exception:
                log.exception("async approval notifier failed")
        try:
            decision = await asyncio.wait_for(req.future, timeout=timeout_s)
            if not decision:
                return False, "Action denied from remote approval.", req.decided_by or "denied"
            return True, "", req.decided_by or "remote_approved"
        except asyncio.TimeoutError:
            return False, "Action withheld: remote approval timed out.", "timeout"
        finally:
            with self._lock:
                self._pending.pop(req.req_id, None)


# Global singleton gate used across BuddyAI
gate = SafetyGate()
