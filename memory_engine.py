"""Evolving long-term memory: SQLite + vector similarity + background fact learner.

Tier 1  ``facts``    - durable profile/preference/project facts, deduplicated and
                       superseded (never silently overwritten) as the user changes.
Tier 2  ``episodes`` - short summaries of past conversations, fixes, builds, corrections.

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

from config import MEMORY
from core import bus
from ollama_client import OllamaClient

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
- episode: one sentence about anything notable that happened (bug solved, decision made, build step), else null.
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

    async def add_episode(self, text: str, kind: str = "conversation") -> None:
        text = text.strip()
        if len(text) < 12:
            return
        vec = await self._embed(text, query=False)
        with self.lock:
            self.db.execute(
                "INSERT INTO episodes(kind, text, created_at, embedding) VALUES (?,?,?,?)",
                (kind, text[:600], time.time(), vec.tobytes()),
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
                    if not row or now - row[2] < 600:  # very recent turns are already in chat history
                        continue
                    text, cat, t = row
                    score = sim
                score += 0.04 * math.exp(-(now - t) / (30 * 86400))
                hits.append(MemoryHit(rid, kind, text, cat, score, t))
        hits.sort(key=lambda h: -h.score)
        return hits[:k]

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
        if self._queue is not None:
            self._queue.put_nowait((user, assistant, workspace))

    def preempt(self) -> None:
        """Called when the user starts a turn: abort in-flight extraction (it is retried later)."""
        if self._learn_task and not self._learn_task.done():
            self._learn_task.cancel()

    async def run_learner(self, idle: asyncio.Event) -> None:
        """Consume finished turns; only works while the assistant is idle so it never adds latency."""
        self._queue = asyncio.Queue(maxsize=50)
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
            if words >= 6:
                await self.add_episode(f"User: {user[:250]} | JARVIS: {assistant[:200]}")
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
        if episode:
            await self.add_episode(episode, "summary")
        elif words >= 6:
            await self.add_episode(f"User: {user[:250]} | JARVIS: {assistant[:200]}")
