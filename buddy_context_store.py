"""Local, dependency-free provenance store for context-aware Buddy actions.

Memories are revisioned, not trained: search is a deterministic keyword/recency
heuristic. Reminders require an explicit timezone-aware future date and approval.
Workspace restoration is performed by a separate adapter; approval never implies
that a browser, note, or application was actually restored.
"""
from __future__ import annotations

from datetime import datetime, timezone
from contextlib import contextmanager
import json
from pathlib import Path
import re
import sqlite3
from typing import Any
from uuid import uuid4


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: str | datetime, name: str) -> datetime:
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError(f"{name} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must include a timezone offset")
    return parsed


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _redact(value: Any, memory_id: str) -> Any:
    if isinstance(value, dict):
        if any(str(value.get(key, "")) == memory_id for key in ("id", "memory_id", "source_id")):
            return {"id": memory_id, "deleted": True}
        return {key: _redact(item, memory_id) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item, memory_id) for item in value]
    return value


class ContextStore:
    """Open a SQLite file, initializing tables without loading desktop services.

    Public return values are JSON-compatible dictionaries. Methods raise
    ``ValueError`` on invalid input/state and ``KeyError`` for unknown IDs.
    Idempotency keys identify one immutable proposed action; reuse with different
    arguments is rejected rather than silently returning an unrelated action.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS context_memories (
                    id TEXT PRIMARY KEY, revision INTEGER NOT NULL,
                    project TEXT, captured_at TEXT NOT NULL,
                    deleted INTEGER NOT NULL DEFAULT 0, body TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS context_memory_revisions (
                    id TEXT NOT NULL, revision INTEGER NOT NULL, body TEXT NOT NULL,
                    PRIMARY KEY (id, revision)
                );
                CREATE TABLE IF NOT EXISTS context_workspaces (
                    id TEXT PRIMARY KEY, project TEXT, captured_at TEXT NOT NULL,
                    body TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS context_actions (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL,
                    idempotency_key TEXT UNIQUE, payload TEXT NOT NULL,
                    created_at TEXT NOT NULL, receipt TEXT
                );
                CREATE TABLE IF NOT EXISTS context_reminders (
                    id TEXT PRIMARY KEY, action_id TEXT NOT NULL UNIQUE,
                    due_at TEXT NOT NULL, body TEXT NOT NULL, notified_at TEXT,
                    FOREIGN KEY (action_id) REFERENCES context_actions(id)
                );
                CREATE INDEX IF NOT EXISTS context_memory_project
                    ON context_memories(project, captured_at);
                CREATE INDEX IF NOT EXISTS context_workspace_project
                    ON context_workspaces(project, captured_at);
            """)
            if "notified_at" not in {row["name"] for row in conn.execute("PRAGMA table_info(context_reminders)")}:
                conn.execute("ALTER TABLE context_reminders ADD COLUMN notified_at TEXT")

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.path), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def save_memory(self, item: dict) -> dict:
        if not isinstance(item, dict) or not str(item.get("text", "")).strip():
            raise ValueError("Memory text is required")
        if not item.get("source"):
            raise ValueError("Memory source is required for provenance")
        if not item.get("kind"):
            raise ValueError("Memory kind is required")
        captured = _timestamp(item.get("captured_at", _now()), "captured_at")
        if item.get("expires_at"):
            _timestamp(item["expires_at"], "expires_at")
        memory_id = str(item.get("id") or uuid4())
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute("SELECT revision,deleted FROM context_memories WHERE id=?", (memory_id,)).fetchone()
            if old and old["deleted"]:
                raise ValueError("Deleted memory IDs cannot be reused")
            revision = item.get("revision", old["revision"] + 1 if old else 1)
            if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
                raise ValueError("revision must be a positive integer")
            if old and revision <= old["revision"]:
                raise ValueError("Memory revision must increase")
            body = {**item, "id": memory_id, "revision": revision,
                    "project": item.get("project"), "captured_at": captured.isoformat()}
            conn.execute("INSERT INTO context_memory_revisions VALUES(?,?,?)", (memory_id, revision, _dump(body)))
            conn.execute("""INSERT INTO context_memories(id,revision,project,captured_at,body)
                         VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                         revision=excluded.revision,project=excluded.project,
                         captured_at=excluded.captured_at,body=excluded.body""",
                         (memory_id, revision, body["project"], captured.astimezone(timezone.utc).isoformat(), _dump(body)))
        return body

    def search(self, query: str, project: str | None = None, limit: int = 5) -> list[dict]:
        """Rank current, undeleted, unexpired rows by lexical overlap then recency.

        The score is an explainable heuristic, never an embedding/reranker claim.
        A supplied project is a hard filter to avoid similar-name project leakage.
        Empty queries return recent memories in the requested project.
        """
        if limit < 1 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        sql = "SELECT body,captured_at FROM context_memories WHERE deleted=0"
        params: tuple = ()
        if project is not None:
            sql += " AND lower(project)=lower(?)"
            params = (project,)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        tokens = set(re.findall(r"[\w]+", query.casefold()))
        now = _now()
        scored = []
        for row in rows:
            body = json.loads(row["body"])
            if body.get("stale") or (body.get("expires_at") and _timestamp(body["expires_at"], "expires_at") <= now):
                continue
            haystack = set(re.findall(r"[\w]+", (body["text"] + " " + str(body.get("project") or "")).casefold()))
            overlap = len(tokens & haystack)
            if tokens and not overlap:
                continue
            scored.append((overlap, row["captured_at"], body["id"], body))
        scored.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)
        return [{**row[3], "retrieval": {"method": "keyword-recency-heuristic", "matched_terms": row[0]}}
                for row in scored[:limit]]

    def delete_memory(self, memory_id: str) -> bool:
        """Tombstone a memory, erase its revision text and redact linked evidence."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT deleted FROM context_memories WHERE id=?", (memory_id,)).fetchone()
            if row is None or row["deleted"]:
                return False
            conn.execute("UPDATE context_memories SET deleted=1,body=? WHERE id=?", (_dump({"id": memory_id, "deleted": True}), memory_id))
            conn.execute("DELETE FROM context_memory_revisions WHERE id=?", (memory_id,))
            for table, column in (("context_reminders", "body"), ("context_actions", "payload"), ("context_workspaces", "body")):
                for linked in conn.execute(f"SELECT id,{column} FROM {table}").fetchall():
                    body = json.loads(linked[column])
                    # Preserve the enclosing action/workspace even if its ID happens
                    # to equal a source ID; only its nested evidence is redacted.
                    redacted = {k: _redact(v, memory_id) for k, v in body.items()}
                    conn.execute(f"UPDATE {table} SET {column}=? WHERE id=?", (_dump(redacted), linked["id"]))
            for action in conn.execute("SELECT id,receipt FROM context_actions WHERE receipt IS NOT NULL").fetchall():
                conn.execute("UPDATE context_actions SET receipt=? WHERE id=?",
                             (_dump(_redact(json.loads(action["receipt"]), memory_id)), action["id"]))
        return True

    def save_workspace(self, snapshot: dict) -> dict:
        if not isinstance(snapshot, dict):
            raise ValueError("Workspace snapshot must be an object")
        captured = _timestamp(snapshot.get("captured_at", _now()), "captured_at")
        body = {**snapshot, "id": str(snapshot.get("id") or uuid4()),
                "captured_at": captured.isoformat(), "project": snapshot.get("project")}
        with self._connect() as conn:
            # Immutable captures: restoring an older session must not silently
            # point at a subsequently overwritten snapshot.
            conn.execute("INSERT INTO context_workspaces VALUES(?,?,?,?)",
                         (body["id"], body["project"], captured.astimezone(timezone.utc).isoformat(), _dump(body)))
        return body

    def get_workspace(self, workspace_id: str) -> dict:
        with self._connect() as conn:
            row = conn.execute("SELECT body FROM context_workspaces WHERE id=?", (workspace_id,)).fetchone()
        if row is None:
            raise KeyError(workspace_id)
        return json.loads(row["body"])

    def latest_workspace(self, project: str | None = None, before: str | datetime | None = None) -> dict | None:
        sql = "SELECT body FROM context_workspaces WHERE 1=1"
        params = []
        if project is not None:
            sql += " AND lower(project)=lower(?)"
            params.append(project)
        if before is not None:
            sql += " AND captured_at<?"
            params.append(_timestamp(before, "before").astimezone(timezone.utc).isoformat())
        sql += " ORDER BY captured_at DESC,id DESC LIMIT 1"
        with self._connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return json.loads(row["body"]) if row else None

    def _propose(self, kind: str, payload: dict, idempotency_key: str | None) -> dict:
        action_id, created = str(uuid4()), _now().isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if idempotency_key is not None:
                existing = conn.execute("SELECT * FROM context_actions WHERE idempotency_key=?", (idempotency_key,)).fetchone()
                if existing:
                    if existing["kind"] != kind or json.loads(existing["payload"]) != payload:
                        raise ValueError("Idempotency key already identifies a different action")
                    return self._action(existing)
            conn.execute("INSERT INTO context_actions VALUES(?,?,?,?,?,?,NULL)",
                         (action_id, kind, "proposed", idempotency_key, _dump(payload), created))
        return self.get_action(action_id)

    def propose_reminder(self, title: str, due_at: str, evidence: list[dict],
                         project: str | None = None, workspace: dict | None = None,
                         idempotency_key: str | None = None) -> dict:
        due = _timestamp(due_at, "due_at")
        if due <= _now():
            raise ValueError("due_at must be in the future")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Reminder title is required")
        if not isinstance(evidence, list) or not evidence or any(not isinstance(item, dict) for item in evidence):
            raise ValueError("Grounded reminder evidence must be a nonempty list of objects")
        return self._propose("reminder", {"title": title.strip(), "due_at": due.isoformat(),
                             "evidence": evidence, "project": project, "workspace": workspace}, idempotency_key)

    def propose_restore(self, workspace: dict, idempotency_key: str | None = None) -> dict:
        if not isinstance(workspace, dict) or not workspace.get("id"):
            raise ValueError("A saved workspace ID is required")
        # Resolve from storage, not an arbitrary client object with the same ID.
        saved = self.get_workspace(workspace["id"])
        return self._propose("restore", {"workspace": saved, "project": saved.get("project")}, idempotency_key)

    @staticmethod
    def _action(row) -> dict:
        payload = json.loads(row["payload"])
        return {**payload, "id": row["id"], "kind": row["kind"], "status": row["status"],
                "created_at": row["created_at"], "idempotency_key": row["idempotency_key"],
                "receipt": json.loads(row["receipt"]) if row["receipt"] else None}

    def get_action(self, action_id: str) -> dict:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM context_actions WHERE id=?", (action_id,)).fetchone()
        if row is None:
            raise KeyError(action_id)
        return self._action(row)

    def confirm_action(self, action_id: str) -> dict:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM context_actions WHERE id=?", (action_id,)).fetchone()
            if row is None:
                raise KeyError(action_id)
            if row["status"] == "rejected":
                raise ValueError("Rejected actions cannot be confirmed")
            if row["status"] != "proposed":
                return self._action(row)
            payload = json.loads(row["payload"])
            if row["kind"] == "reminder":
                if _timestamp(payload["due_at"], "due_at") <= _now():
                    raise ValueError("Reminder due time has passed; propose a new time")
                if any(item.get("deleted") for item in payload.get("evidence", [])):
                    raise ValueError("Reminder evidence was deleted; resolve context again")
                reminder_id = str(uuid4())
                reminder = {**payload, "id": reminder_id, "action_id": action_id, "created_at": _now().isoformat()}
                conn.execute("INSERT INTO context_reminders(id,action_id,due_at,body) VALUES(?,?,?,?)",
                             (reminder_id, action_id, _timestamp(payload["due_at"], "due_at").astimezone(timezone.utc).isoformat(), _dump(reminder)))
                receipt = {"verified": True, "operation": "local_reminder_created", "reminder_id": reminder_id,
                           "verified_at": _now().isoformat(), "delivery": "stored_locally"}
                status = "verified"
            elif row["kind"] == "restore":
                status, receipt = "approved", {"verified": False, "operation": "restore_approved",
                                               "approved_at": _now().isoformat()}
            else:
                raise ValueError("Unknown action kind")
            conn.execute("UPDATE context_actions SET status=?,receipt=? WHERE id=?",
                         (status, _dump(receipt), action_id))
        return self.get_action(action_id)

    def reject_action(self, action_id: str) -> dict:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status FROM context_actions WHERE id=?", (action_id,)).fetchone()
            if row is None:
                raise KeyError(action_id)
            if row["status"] not in ("proposed", "rejected"):
                raise ValueError("Only proposed actions can be rejected")
            conn.execute("UPDATE context_actions SET status='rejected' WHERE id=?", (action_id,))
        return self.get_action(action_id)

    def record_restore_result(self, action_id: str, results: list[dict]) -> dict:
        if not isinstance(results, list) or any(not isinstance(item, dict) or type(item.get("verified")) is not bool for item in results):
            raise ValueError("Each restore result requires an explicit verified boolean")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT kind,status FROM context_actions WHERE id=?", (action_id,)).fetchone()
            if row is None:
                raise KeyError(action_id)
            if row["kind"] != "restore" or row["status"] != "approved":
                raise ValueError("Restoration must be approved and not already recorded")
            verified = sum(item["verified"] for item in results)
            status = "verified" if results and verified == len(results) else "partial" if verified else "failed"
            receipt = {"verified": status == "verified", "operation": "workspace_restore", "results": results,
                       "verified_at": _now().isoformat()}
            conn.execute("UPDATE context_actions SET status=?,receipt=? WHERE id=?", (status, _dump(receipt), action_id))
        return self.get_action(action_id)

    def list_reminders(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT body FROM context_reminders ORDER BY due_at,id").fetchall()
        return [json.loads(row["body"]) for row in rows]

    def claim_due_reminders(self, now: str | datetime | None = None) -> list[dict]:
        """Atomically claim due notifications once, surviving service restarts.

        ``status=notified`` means notification delivery was claimed by the local
        runtime, not that a client received it. A crash between this commit and
        websocket delivery can lose a notification; reminder storage remains.
        """
        instant = _timestamp(now, "now") if now is not None else _now()
        instant = instant.astimezone(timezone.utc).isoformat()
        claimed = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("SELECT id,body FROM context_reminders WHERE notified_at IS NULL AND due_at<=? ORDER BY due_at,id", (instant,)).fetchall()
            for row in rows:
                body = {**json.loads(row["body"]), "status": "notified", "notified_at": instant}
                conn.execute("UPDATE context_reminders SET notified_at=?,body=? WHERE id=?", (instant, _dump(body), row["id"]))
                claimed.append(body)
        return claimed
