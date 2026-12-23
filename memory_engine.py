"""Evolving long-term memory: SQLite + vector similarity + background fact learner.

Tier 1  ``facts``    - durable profile/preference/project facts, deduplicated and
                       superseded (never silently overwritten) as the user changes.
Tier 2  ``episodes`` - one-sentence understandings. Raw chat transcripts are compacted, never recalled.

Vectors come from Ollama's ``nomic-embed-text`` and are stored as float32 blobs;
search is a NumPy dot product over an in-RAM matrix, which is instant at personal
scale (tens of thousands of rows) and avoids native SQLite extensions on Windows.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import sqlite3
import threading
import time
from dataclasses import dataclass

import numpy as np

from config import DATA_DIR, MEMORY
from core import bus
from ollama_client import OllamaClient

USER_MD_PATH = DATA_DIR / "USER.md"
MEMORY_MD_PATH = DATA_DIR / "MEMORY.md"

log = logging.getLogger("jarvis.memory")

SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    fact TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.7,
    source TEXT NOT NULL DEFAULT 'extractor',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    times_seen INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1,
    superseded_by INTEGER,
    embedding BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at REAL NOT NULL,
    embedding BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS facts_active ON facts(active);
"""

EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "facts": {
            "type": "array",
            "maxItems": 3,
            "items": {
                "type": "object",
                "properties": {
                    "fact": {"type": "string"},
                    "category": {"type": "string", "enum": list(MEMORY.categories)},
                    "confidence": {"type": "number"},
                    "replaces_id": {"type": ["integer", "null"]},
                },
                "required": ["fact", "category", "confidence", "replaces_id"],
            },
        },
        "episode": {"type": ["string", "null"]},
    },
    "required": ["facts", "episode"],
}

EXTRACT_PROMPT = """You maintain a long-term memory about the USER of a desktop assistant.
Extract only NEW, durable facts that the USER THEMSELVES STATED in their message and that will still be true in a few weeks:
ongoing projects and their state, tech stack, coding style, hardware/setup, workflow habits, preferences, personal details, and corrections to earlier facts.

Rules:
- Write each fact as a short third-person statement starting with "User" (e.g. "User is building a robot arm with an ESP32").
- Use ONLY the USER message as evidence. The assistant reply is context; never store its guesses or descriptions.
- Never store what is currently on screen, which apps/windows are open, or what the user is doing this minute.
- Skip small talk, questions, one-off requests, anything about the assistant, and anything already in KNOWN FACTS.
- If the user contradicts or updates a known fact, output the new fact and set replaces_id to that fact's id.
- confidence: 0.9 if stated explicitly, 0.6 if only implied.
- episode: one sentence of what was learned or decided, with no quotes and no dialogue, else null.
- Return {"facts": [], "episode": null} when nothing is worth saving (this is the usual case).

KNOWN FACTS (id: fact):
{known}

USER: {user}
ASSISTANT (context only): {assistant}"""

TRANSIENT = re.compile(
    r"\b(open (apps|windows|tabs)|apps? open|windows? open|on (the|their|his|her) screen|currently (viewing|looking|editing)|"
    r"right now|is editing|is viewing|is looking at)\b",
    re.I,
)
CHAT_LOG = re.compile(r"^\s*user\s*:|^\s*assistant\s*:|\|\s*(?:JARVIS|Buddy)\s*:", re.I)

COMPACT_SCHEMA = {
    "type": "object",
    "properties": {
        "facts": {"type": "array", "maxItems": 6, "items": {"type": "string"}},
        "understanding": {"type": "string"},
    },
    "required": ["facts", "understanding"],
}

COMPACT_PROMPT = """These lines are leftovers from old chats. Do not quote them and do not retell the conversation.
facts: up to 6 durable third-person statements that will still matter in a few weeks. Each starts with "User". Skip one-off tasks, tool output, and anything already listed.
understanding: one or two sentences of what the user is working toward and what was decided. No dialogue.

ALREADY KNOWN:
{known}

OLD CHATS:
{chats}"""


def chat_log(text: str) -> bool:
    return bool(CHAT_LOG.search(text or ""))


def complete_note(text: str, limit: int = 320) -> str:
    """Trim to a finished sentence so a memory is not cut off mid-thought."""
    text = " ".join((text or "").split()).strip()
    if len(text) > limit:
        text = text[:limit].rstrip()
    if text.endswith((".", "!", "?")):
        return text
    stop = max(text.rfind(". "), text.rfind("! "), text.rfind("? "))
    if stop >= 40:
        return text[: stop + 1].strip()
    return text.rstrip(" ,;:") + "…"


PERSONAL_HINT = re.compile(
    r"\b(i|i'm|im|i am|my|mine|we|our|prefer|switch(ed)?|use|using|working on|building|don't|do not|always|never|"
    r"remember|call me|actually|instead)\b",
    re.I,
)


@dataclass
class MemoryHit:
    id: int
    kind: str          # "fact" | "episode"
    text: str
    category: str
    score: float
    created_at: float

    def fmt(self) -> str:
        age = _age(self.created_at)
        label = self.category if self.kind == "fact" else "past"
        return f"[{label}, {age}] {self.text}"


def _age(t: float) -> str:
    d = time.time() - t
    if d < 3600:
        return f"{int(d / 60)}m ago"
    if d < 86400:
        return f"{int(d / 3600)}h ago"
    return f"{int(d / 86400)}d ago"


class MemoryEngine:
    def __init__(self, client: OllamaClient) -> None:
        self.client = client
        self.db = sqlite3.connect(MEMORY.db_path, check_same_thread=False)
        self.db.executescript(SCHEMA)
        self._fts_enabled = self._init_fts()
        self.lock = threading.RLock()
        self._fact_ids = np.zeros(0, dtype=np.int64)
        self._fact_mat = np.zeros((0, 0), dtype=np.float32)
        self._ep_ids = np.zeros(0, dtype=np.int64)
        self._ep_mat = np.zeros((0, 0), dtype=np.float32)
        self._queue: asyncio.Queue | None = None
        self._learn_task: asyncio.Task | None = None
        self._reload_index()

    # ---------------------------------------------------------------- index
    def _reload_index(self) -> None:
        with self.lock:
            rows = self.db.execute("SELECT id, embedding FROM facts WHERE active=1").fetchall()
            self._fact_ids, self._fact_mat = self._stack(rows)
            rows = self.db.execute("SELECT id, embedding FROM episodes").fetchall()
            self._ep_ids, self._ep_mat = self._stack(rows)

    @staticmethod
    def _stack(rows) -> tuple[np.ndarray, np.ndarray]:
        if not rows:
            return np.zeros(0, dtype=np.int64), np.zeros((0, 0), dtype=np.float32)
        ids = np.array([r[0] for r in rows], dtype=np.int64)
        mat = np.stack([np.frombuffer(r[1], dtype=np.float32) for r in rows])
        return ids, mat

    async def _embed(self, text: str, query: bool) -> np.ndarray:
        prefix = "search_query: " if query else "search_document: "
        vec = np.asarray((await self.client.embed([prefix + text]))[0], dtype=np.float32)
        n = np.linalg.norm(vec)
        return vec / n if n else vec

    @staticmethod
    def _sims(mat: np.ndarray, vec: np.ndarray) -> np.ndarray:
        if mat.size == 0 or mat.shape[1] != vec.shape[0]:
            return np.zeros(0, dtype=np.float32)
        return mat @ vec

    # ---------------------------------------------------------------- writes
    async def add_fact(
        self,
        fact: str,
        category: str = "other",
        confidence: float = 0.8,
        source: str = "extractor",
        supersede_old: bool = False,
        replaces_id: int | None = None,
    ) -> dict:
        fact = fact.strip().rstrip(".") + "."
        category = category if category in MEMORY.categories else "other"
        vec = await self._embed(fact, query=False)
        now = time.time()
        with self.lock:
            sims = self._sims(self._fact_mat, vec)
            best = int(np.argmax(sims)) if sims.size else -1
            best_sim = float(sims[best]) if best >= 0 else 0.0
            best_id = int(self._fact_ids[best]) if best >= 0 else None

            if best_id is not None and best_sim >= MEMORY.duplicate_similarity and replaces_id in (None, best_id):
                self.db.execute(
                    "UPDATE facts SET updated_at=?, times_seen=times_seen+1, confidence=MAX(confidence, ?) WHERE id=?",
                    (now, confidence, best_id),
                )
                self.db.commit()
                return {"action": "reinforced", "id": best_id}

            old_id = replaces_id
            if old_id is None and supersede_old and best_id is not None and best_sim >= MEMORY.supersede_similarity:
                old_id = best_id
            cur = self.db.execute(
                "INSERT INTO facts(category, fact, confidence, source, created_at, updated_at, embedding) VALUES (?,?,?,?,?,?,?)",
                (category, fact, float(confidence), source, now, now, vec.tobytes()),
            )
            new_id = cur.lastrowid
            replaced = None
            if old_id is not None:
                row = self.db.execute("SELECT fact FROM facts WHERE id=? AND active=1", (old_id,)).fetchone()
                if row:
                    replaced = row[0]
                    self.db.execute("UPDATE facts SET active=0, superseded_by=? WHERE id=?", (new_id, old_id))
            self.db.commit()
            self._reload_index()
        action = "superseded" if replaced else "added"
        log.info("memory %s: %s%s", action, fact, f" (was: {replaced})" if replaced else "")
        bus.emit("memory_learned", {"fact": fact, "category": category, "action": action, "replaced": replaced})
        return {"action": action, "id": new_id, "replaced": replaced}

    async def add_episode(self, text: str, kind: str = "understanding") -> None:
        text = " ".join(text.split()).strip()
        text = complete_note(text)
        if len(text) < 12 or chat_log(text):
            return
        vec = await self._embed(text, query=False)
        with self.lock:
            self.db.execute(
                "INSERT INTO episodes(kind, text, created_at, embedding) VALUES (?,?,?,?)",
                (kind, text, time.time(), vec.tobytes()),
            )
            self.db.commit()
            self._reload_index()

    # ---------------------------------------------------------------- reads
    async def retrieve(self, query: str, k: int = MEMORY.top_k, min_sim: float = MEMORY.min_similarity) -> list[MemoryHit]:
        if not query.strip() or (self._fact_ids.size == 0 and self._ep_ids.size == 0):
            return []
        vec = await self._embed(query, query=True)
        now = time.time()
        cands: list[tuple[float, str, int, float]] = []
        with self.lock:
            for kind, ids, mat in (("fact", self._fact_ids, self._fact_mat), ("episode", self._ep_ids, self._ep_mat)):
                sims = self._sims(mat, vec)
                for i in np.argsort(-sims)[: k * 3]:
                    if sims[i] >= min_sim:
                        cands.append((float(sims[i]), kind, int(ids[i]), 0.0))
            hits: list[MemoryHit] = []
            for sim, kind, rid, _ in cands:
                if kind == "fact":
                    row = self.db.execute("SELECT fact, category, updated_at, confidence FROM facts WHERE id=?", (rid,)).fetchone()
                    if not row:
                        continue
                    text, cat, t, conf = row
                    score = sim + 0.05 * conf
                else:
                    row = self.db.execute("SELECT text, kind, created_at FROM episodes WHERE id=?", (rid,)).fetchone()
                    if not row or now - row[2] < 600 or chat_log(row[0]):
                        continue
                    text, cat, t = row
                    score = sim
                score += 0.04 * math.exp(-(now - t) / (30 * 86400))
                hits.append(MemoryHit(rid, kind, text, cat, score, t))
        hits.sort(key=lambda h: -h.score)
        return hits[:k]

    def _init_fts(self) -> bool:
        try:
            self.db.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS session_fts "
                "USING fts5(session_id, role, content, workspace, created_at UNINDEXED)"
            )
            self.db.commit()
            return True
        except Exception as e:
            log.warning("FTS5 unavailable, falling back to LIKE search: %s", e)
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS session_turns ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, "
                "content TEXT, workspace TEXT, created_at REAL)"
            )
            self.db.commit()
            return False

    def add_session_turn(self, session_id: str, role: str, content: str, workspace: str = "") -> None:
        text = (content or "").strip()
        if not text:
            return
        now = time.time()
        with self.lock:
            if self._fts_enabled:
                self.db.execute(
                    "INSERT INTO session_fts (session_id, role, content, workspace, created_at) VALUES (?, ?, ?, ?, ?)",
                    (session_id, role, text, workspace, str(now)),
                )
            else:
                self.db.execute(
                    "INSERT INTO session_turns (session_id, role, content, workspace, created_at) VALUES (?, ?, ?, ?, ?)",
                    (session_id, role, text, workspace, now),
                )
            self.db.commit()

    def search_fts(self, query: str, limit: int = 8) -> list[dict]:
        """Full-text search across past session turns (Hermes-style FTS5)."""
        terms = re.findall(r"[a-zA-Z0-9_]{2,}", query or "")
        if not terms:
            return []
        with self.lock:
            if self._fts_enabled:
                fts_q = " OR ".join(f'"{t}"' for t in terms[:8])
                rows = self.db.execute(
                    "SELECT session_id, role, content, workspace, created_at, bm25(session_fts) AS rank "
                    "FROM session_fts WHERE session_fts MATCH ? ORDER BY rank LIMIT ?",
                    (fts_q, limit),
                ).fetchall()
                return [
                    {"session_id": r[0], "role": r[1], "content": r[2], "workspace": r[3], "created_at": float(r[4] or 0)}
                    for r in rows
                ]
            like_q = f"%{terms[0]}%"
            rows = self.db.execute(
                "SELECT session_id, role, content, workspace, created_at "
                "FROM session_turns WHERE content LIKE ? ORDER BY created_at DESC LIMIT ?",
                (like_q, limit),
            ).fetchall()
            return [
                {"session_id": r[0], "role": r[1], "content": r[2], "workspace": r[3], "created_at": float(r[4] or 0)}
                for r in rows
            ]

    def sync_markdown_profiles(self) -> None:
        """Write/update human-readable USER.md and MEMORY.md from durable facts."""
        facts = self.known_facts(limit=60)
        profile_cats = {"profile", "preference", "hardware"}
        user_lines = [f"- {fact}" for _id, cat, fact in facts if cat in profile_cats]
        mem_lines = [f"- [{cat}] {fact}" for _id, cat, fact in facts if cat not in profile_cats]

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        user_md = "# User Profile\n\n" + ("\n".join(user_lines) if user_lines else "- (No profile facts recorded yet)") + "\n"
        mem_md = "# Long-Term Memory\n\n" + ("\n".join(mem_lines) if mem_lines else "- (No project/workflow facts recorded yet)") + "\n"
        USER_MD_PATH.write_text(user_md, encoding="utf-8")
        MEMORY_MD_PATH.write_text(mem_md, encoding="utf-8")

    def read_user_profile(self, max_chars: int = 1200) -> str:
        """Return USER.md + MEMORY.md summary for prompt context."""
        parts = []
        for label, path in (("USER.md", USER_MD_PATH), ("MEMORY.md", MEMORY_MD_PATH)):
            if path.is_file():
                txt = path.read_text(encoding="utf-8", errors="ignore").strip()
                if txt:
                    parts.append(f"[{label}]\n{txt[:max_chars // 2]}")
        return "\n\n".join(parts)

    def known_facts(self, limit: int = 40) -> list[tuple[int, str, str]]:
        with self.lock:
            return self.db.execute(
                "SELECT id, category, fact FROM facts WHERE active=1 ORDER BY updated_at DESC LIMIT ?", (limit,)
            ).fetchall()

    def stats(self) -> dict:
        with self.lock:
            f = self.db.execute("SELECT COUNT(*) FROM facts WHERE active=1").fetchone()[0]
            e = self.db.execute("SELECT COUNT(*) FROM episodes").fetchone()[0]
        return {"facts": f, "episodes": e}

    # ------------------------------------------------------- background learner
    def queue_turn(self, user: str, assistant: str, workspace: str) -> None:
        self.add_session_turn("default", "user", user, workspace)
        self.add_session_turn("default", "assistant", assistant, workspace)
        if self._queue is not None:
            self._queue.put_nowait((user, assistant, workspace))

    def preempt(self) -> None:
        """Called when the user starts a turn: abort in-flight extraction (it is retried later)."""
        if self._learn_task and not self._learn_task.done():
            self._learn_task.cancel()

    async def run_learner(self, idle: asyncio.Event) -> None:
        """Consume finished turns; only works while the assistant is idle so it never adds latency."""
        self._queue = asyncio.Queue(maxsize=50)
        await idle.wait()
        try:
            removed = await self.compact_chats()
            await self.merge_understandings()
            if removed:
                log.info("compacted %s chat memories into an understanding", removed)
        except Exception as e:
            log.warning("memory compact failed: %s", e)
        while True:
            item = await self._queue.get()
            for _attempt in range(5):
                await idle.wait()
                await asyncio.sleep(1.5)  # let a quick follow-up question start first
                if not idle.is_set():
                    continue
                self._learn_task = asyncio.create_task(self._learn(*item))
                try:
                    await self._learn_task
                    break
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                    log.debug("fact extraction preempted by user turn; will retry")
                except Exception as e:
                    log.warning("fact extraction failed: %s", e)
                    break

    async def _learn(self, user: str, assistant: str, workspace: str) -> None:
        words = len(user.split())
        if words < 3 and not PERSONAL_HINT.search(user):
            return
        if not MEMORY.extractor_enabled or (words < 6 and not PERSONAL_HINT.search(user)):
            return
        related = await self.retrieve(user, k=6, min_sim=0.35)
        rel_facts = [h for h in related if h.kind == "fact"]
        known = "\n".join(f"{h.id}: {h.text}" for h in rel_facts) or "(none)"
        prompt = (
            EXTRACT_PROMPT.replace("{known}", known)
            .replace("{user}", user[:1200])
            .replace("{assistant}", assistant[:800])
        )
        msg = await self.client.chat(
            [{"role": "user", "content": prompt}],
            options={"temperature": 0.1, "num_predict": 300, "repeat_penalty": 1.05, "frequency_penalty": 0.0},
            fmt=EXTRACT_SCHEMA,
        )
        try:
            data = json.loads(msg.get("content") or "{}")
        except json.JSONDecodeError:
            log.debug("extractor returned non-JSON: %s", msg.get("content"))
            return
        valid_ids = {h.id for h in rel_facts}
        for f in data.get("facts", [])[:3]:
            text = (f.get("fact") or "").strip()
            if len(text) < 8 or not text.lower().startswith("user") or float(f.get("confidence", 0)) < 0.7:
                continue
            if TRANSIENT.search(text):
                continue
            rid = f.get("replaces_id")
            await self.add_fact(
                text,
                f.get("category", "other"),
                float(f.get("confidence", 0.6)),
                source="extractor",
                replaces_id=rid if rid in valid_ids else None,
            )
        episode = data.get("episode")
        if isinstance(episode, str):
            await self.add_episode(episode, "understanding")

    async def compact_chats(self) -> int:
        """Turn stored chat transcripts into a few facts and one understanding, then delete the transcripts."""
        with self.lock:
            rows = self.db.execute(
                "SELECT id, text FROM episodes WHERE text LIKE 'User:%' OR text LIKE '%| JARVIS:%' OR text LIKE '%| Buddy:%' ORDER BY id"
            ).fetchall()
        if not rows:
            return 0
        known = "\n".join(fact for _id, _cat, fact in self.known_facts(20)) or "(none)"
        removed = 0
        for batch in _compact_batches(rows):
            chats = "\n".join(f"- {text}" for _id, text in batch)
            prompt = COMPACT_PROMPT.replace("{known}", known).replace("{chats}", chats)
            msg = await self.client.chat(
                [{"role": "user", "content": prompt}],
                options={"temperature": 0.1, "num_predict": 420, "repeat_penalty": 1.05, "frequency_penalty": 0.0},
                fmt=COMPACT_SCHEMA,
            )
            try:
                data = json.loads(msg.get("content") or "{}")
            except json.JSONDecodeError:
                log.debug("compact returned non-JSON")
                continue
            kept = False
            for fact in (data.get("facts") or [])[:6]:
                text = str(fact or "").strip()
                if len(text) < 8 or not text.lower().startswith("user") or chat_log(text):
                    continue
                await self.add_fact(text, "other", 0.75, source="compact")
                known += "\n" + text
                kept = True
            understanding = data.get("understanding")
            if isinstance(understanding, str) and len(understanding.strip()) >= 12 and not chat_log(understanding):
                await self.add_episode(understanding, "understanding")
                kept = True
            if not kept:
                log.warning("compact batch produced nothing; leaving %s chats", len(batch))
                continue
            ids = [row_id for row_id, _text in batch]
            with self.lock:
                self.db.executemany("DELETE FROM episodes WHERE id=?", [(row_id,) for row_id in ids])
                self.db.commit()
                self._reload_index()
            removed += len(ids)
        await self.merge_understandings()
        return removed

    async def merge_understandings(self) -> None:
        """Collapse several overlapping understandings into one short note."""
        with self.lock:
            rows = self.db.execute(
                "SELECT id, text FROM episodes WHERE kind='understanding' ORDER BY id"
            ).fetchall()
        if len(rows) < 2:
            return
        prompt = (
            "Merge these notes into one understanding of at most two sentences. "
            "State what the user is doing and what was decided. Do not quote or list the notes.\n\n"
            + "\n".join(f"- {text}" for _row_id, text in rows)
        )
        msg = await self.client.chat(
            [{"role": "user", "content": prompt}],
            options={"temperature": 0.1, "num_predict": 180, "repeat_penalty": 1.05, "frequency_penalty": 0.0},
        )
        text = " ".join((msg.get("content") or "").split())
        if len(text) < 12 or chat_log(text):
            return
        await self.add_episode(text, "understanding")
        with self.lock:
            self.db.executemany("DELETE FROM episodes WHERE id=?", [(row_id,) for row_id, _text in rows])
            self.db.commit()
            self._reload_index()


def _compact_batches(rows, budget: int = 4200):
    batches: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    size = 0
    for row_id, text in rows:
        piece = " ".join(str(text).split())[:160]
        if current and size + len(piece) > budget:
            batches.append(current)
            current, size = [], 0
        current.append((row_id, piece))
        size += len(piece) + 3
    if current:
        batches.append(current)
    return batches
