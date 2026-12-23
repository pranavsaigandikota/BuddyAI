"""LEDGER core. Standard library only. One process, one thread.

Small model proposes actions. Risky ones wait in a queue (SQLite). The big model
is loaded only when waiting has cost as much as loading, then judges the whole queue.
"""
import json, math, random, sqlite3, time
from dataclasses import dataclass
from typing import Callable, Optional

READ, REVERSIBLE, IRREVERSIBLE = "read", "reversible", "irreversible"
MAX_TICKET_CHARS = 2400          # about 600 tokens

@dataclass
class Tool:
    name: str
    kind: str                    # READ, REVERSIBLE or IRREVERSIBLE (set by you, never by a model)
    args: dict                   # required arguments, e.g. {"path": str}
    run: Callable                # READ/IRREVERSIBLE: run(args). REVERSIBLE: run(args) stages, returns a handle
    commit: Optional[Callable] = None       # REVERSIBLE only: commit(handle)
    discard: Optional[Callable] = None      # REVERSIBLE only: discard(handle), must restore the old state
    fingerprint: Optional[Callable] = None  # fingerprint(args) -> str. MUST include the target's name

SCHEMA = """
CREATE TABLE IF NOT EXISTS actions(id INTEGER PRIMARY KEY, agent TEXT, goal TEXT, tool TEXT,
  args TEXT, context TEXT, handle TEXT, fp TEXT, weight REAL, created REAL, status TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS trust(agent TEXT, tool TEXT, passes INT, fails INT, PRIMARY KEY(agent, tool));
CREATE TABLE IF NOT EXISTS guards(id INTEGER PRIMARY KEY, rule TEXT, hits INT DEFAULT 0, active INT DEFAULT 1);
"""

def trusted(passes, fails, floor=0.95, q=0.10):
    """True if the 10th percentile of Beta(1+passes, 1+fails) is at least `floor`."""
    a, b = 1 + passes, 1 + fails
    n = a + b - 1
    cdf = 0.0                                   # P(success rate <= floor)
    for j in range(a, n + 1):
        cdf += math.exp(math.lgamma(n + 1) - math.lgamma(j + 1) - math.lgamma(n - j + 1)
                        + j * math.log(floor) + (n - j) * math.log(1 - floor))
    return cdf <= q

def guard_blocks(rule, tool, args):
    """A rule is data, not code: {"tool","arg","op","value"}. Guards only block."""
    if rule["tool"] != tool:
        return False
    op, value, x = rule["op"], rule.get("value"), args.get(rule["arg"])
    if op == "missing":
        return x is None or x == ""
    if x is None:
        return False
    if op == "equals":
        return x == value
    if op == "contains":
        return str(value) in str(x)
    if op == "starts_with":
        return str(x).startswith(str(value))
    if op in ("greater_than", "less_than"):
        try:
            return float(x) > float(value) if op == "greater_than" else float(x) < float(value)
        except (TypeError, ValueError):
            return False
    return False

class Ledger:
    def __init__(self, path, tools, judge=None, swap_seconds=20.0, audit_rate=0.05,
                 use_trust=True, clock=time.time, rng=random.random):
        """judge(tickets) -> {id: {"verdict": "PASS"|"FAIL", "reason": str, "rule": dict|None}}
        judge loads the big model, judges, unloads, reloads the small one. None = no big model."""
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.tools = {t.name: t for t in tools}
        self.judge, self.swap_seconds = judge, swap_seconds
        self.audit_rate, self.use_trust = audit_rate, use_trust
        self.clock, self.rng = clock, rng
        self.feedback = {}                       # agent -> list of messages for its next prompt
        # A crash during commit: we cannot know if it happened. Ask a human, never retry.
        self.db.execute("UPDATE actions SET status='needs_human', reason='crash during commit' "
                        "WHERE status='committing'")

    # ---------- submit ----------
    def submit(self, agent, goal, tool_name, args, weight=1.0, context=""):
        """Returns (status, detail). status: done | queued | rejected"""
        tool = self.tools.get(tool_name)
        if tool is None:
            return "rejected", "unknown tool"
        for name, typ in tool.args.items():
            if not isinstance(args.get(name), typ):
                return "rejected", f"argument '{name}' must be {typ.__name__}"
        for gid, rule in self.db.execute("SELECT id, rule FROM guards WHERE active=1").fetchall():
            if guard_blocks(json.loads(rule), tool_name, args):
                self.db.execute("UPDATE guards SET hits=hits+1 WHERE id=?", (gid,))
                return "rejected", f"blocked by guard {gid}: {rule}"
        if tool.kind == READ:
            return "done", tool.run(args)
        row = dict(agent=agent, goal=goal, tool=tool_name, args=json.dumps(args), context=context, handle=None,
                   fp=tool.fingerprint(args) if tool.fingerprint else None,
                   weight=weight, created=self.clock(), status="pending", reason=None)
        if len(json.dumps([goal, tool_name, args, context])) > MAX_TICKET_CHARS:
            row["status"], row["reason"] = "needs_human", "too large to judge without cutting"
        if tool.kind == REVERSIBLE:
            row["handle"] = json.dumps(tool.run(args))
        cur = self.db.execute(f"INSERT INTO actions({','.join(row)}) VALUES({','.join('?'*len(row))})",
                              list(row.values()))
        if row["status"] == "pending" and self._may_skip(agent, tool, cur.lastrowid):
            self._commit(cur.lastrowid)
            return "done", "committed (trusted)"
        return "queued", cur.lastrowid

    def _may_skip(self, agent, tool, action_id):
        if not self.use_trust or tool.kind != REVERSIBLE:
            return False
        earlier = self.db.execute("SELECT 1 FROM actions WHERE agent=? AND id<? AND status IN "
                                  "('pending','needs_human')", (agent, action_id)).fetchone()
        if earlier:                              # never commit ahead of an unjudged step
            return False
        t = self.db.execute("SELECT passes, fails FROM trust WHERE agent=? AND tool=?",
                            (agent, tool.name)).fetchone() or (0, 0)
        return trusted(*t) and self.rng() >= self.audit_rate

    # ---------- when to load the big model ----------
    def pending(self):
        return self.db.execute("SELECT id, agent, goal, tool, args, weight, created, context FROM actions "
                               "WHERE status='pending' ORDER BY id").fetchall()

    def should_flush(self, nothing_else_to_run=False):
        rows = self.pending()
        if not rows or self.judge is None:
            return False
        now = self.clock()
        waiting_cost = sum(r[5] * (now - r[6]) for r in rows)        # weight x seconds waited
        return waiting_cost >= self.swap_seconds or nothing_else_to_run

    # ---------- judge the queue ----------
    def flush(self):
        rows = self.pending()
        if not rows or self.judge is None:
            return
        tickets = [dict(id=r[0], goal=r[2], tool=r[3], args=json.loads(r[4]), context=r[7]) for r in rows]
        verdicts = self.judge(tickets)           # if this raises, everything stays pending
        failed_agents, held = set(), set()
        for r in rows:                           # oldest first
            action_id, agent, tool_name, args = r[0], r[1], r[3], json.loads(r[4])
            if agent in failed_agents or agent in held or self._blocked(agent, action_id):
                held.add(agent)                  # never commit ahead of an unresolved step
                continue
            v = verdicts.get(action_id)
            if v is None or v.get("verdict") not in ("PASS", "FAIL"):
                held.add(agent)                  # no clear verdict: stays pending
                continue
            ok = v["verdict"] == "PASS"
            self._record_trust(agent, tool_name, ok)
            if ok:
                self._commit(action_id)
            else:
                failed_agents.add(agent)
                self.feedback.setdefault(agent, []).append(
                    f"Rejected {tool_name} {json.dumps(args)}: {v.get('reason', '')}")
                if v.get("rule"):
                    self.add_guard(v["rule"], action_id)
                self._discard_from(agent, action_id, v.get("reason", ""))

    def _blocked(self, agent, action_id):
        return self.db.execute("SELECT 1 FROM actions WHERE agent=? AND id<? AND status IN "
                               "('pending','needs_human')", (agent, action_id)).fetchone() is not None

    def _discard_from(self, agent, first_id, reason):
        """Discard this step and every later one, NEWEST first so staged changes unwind correctly."""
        ids = self.db.execute("SELECT id FROM actions WHERE agent=? AND id>=? AND status IN "
                              "('pending','needs_human') ORDER BY id DESC", (agent, first_id)).fetchall()
        for (i,) in ids:
            self._discard(i, reason if i == first_id else "an earlier step failed")

    # ---------- a person decides ----------
    def needs_human(self):
        return self.db.execute("SELECT id, agent, tool, args, reason FROM actions "
                               "WHERE status IN ('needs_human','pending') ORDER BY id").fetchall()

    def approve(self, action_id):
        row = self.db.execute("SELECT agent, tool, args, status FROM actions WHERE id=?",
                              (action_id,)).fetchone()
        if not row or row[3] not in ("pending", "needs_human") or self._blocked(row[0], action_id):
            return False
        tool = self.tools[row[1]]
        if tool.fingerprint:                     # the person approves the target as it is now
            self.db.execute("UPDATE actions SET fp=? WHERE id=?",
                            (tool.fingerprint(json.loads(row[2])), action_id))
        self._commit(action_id)
        return True

    def reject(self, action_id):
        row = self.db.execute("SELECT agent, status FROM actions WHERE id=?", (action_id,)).fetchone()
        if row and row[1] in ("pending", "needs_human"):
            self._discard_from(row[0], action_id, "rejected by a person")

    def _record_trust(self, agent, tool, ok):
        self.db.execute("INSERT OR IGNORE INTO trust VALUES(?,?,0,0)", (agent, tool))
        col = "passes" if ok else "fails"
        self.db.execute(f"UPDATE trust SET {col}={col}+1 WHERE agent=? AND tool=?", (agent, tool))

    def _commit(self, action_id):
        tool_name, args, handle, fp = self.db.execute(
            "SELECT tool, args, handle, fp FROM actions WHERE id=?", (action_id,)).fetchone()
        tool, args = self.tools[tool_name], json.loads(args)
        if tool.fingerprint and tool.fingerprint(args) != fp:
            self._set(action_id, "needs_human", "target changed while waiting")
            return
        self._set(action_id, "committing")
        try:
            if tool.kind == REVERSIBLE:
                tool.commit(json.loads(handle))
            else:
                tool.run(args)
        except Exception as e:
            self._set(action_id, "needs_human", f"commit error: {e}")
            return
        self._set(action_id, "committed")
        if tool.fingerprint:                     # our own change must not look like outside interference
            agent = self.db.execute("SELECT agent FROM actions WHERE id=?", (action_id,)).fetchone()[0]
            later = self.db.execute("SELECT id, args FROM actions WHERE agent=? AND tool=? AND fp=? AND id>? "
                                    "AND status IN ('pending','needs_human')",
                                    (agent, tool_name, fp, action_id)).fetchall()
            for i, a in later:
                self.db.execute("UPDATE actions SET fp=? WHERE id=?", (tool.fingerprint(json.loads(a)), i))

    def _discard(self, action_id, reason):
        tool_name, handle = self.db.execute("SELECT tool, handle FROM actions WHERE id=?",
                                            (action_id,)).fetchone()
        tool = self.tools[tool_name]
        if tool.kind == REVERSIBLE:
            tool.discard(json.loads(handle))
        self._set(action_id, "discarded", reason)

    def _set(self, action_id, status, reason=None):
        self.db.execute("UPDATE actions SET status=?, reason=? WHERE id=?", (status, reason, action_id))

    # ---------- guards ----------
    def add_guard(self, rule, bad_id):
        """Activate only if it blocks the bad action and no action that was ever committed."""
        ops = {"missing", "equals", "contains", "starts_with", "greater_than", "less_than"}
        if not isinstance(rule, dict) or rule.get("op") not in ops or not {"tool", "arg"} <= rule.keys():
            return False
        tool, args = self.db.execute("SELECT tool, args FROM actions WHERE id=?", (bad_id,)).fetchone()
        if not guard_blocks(rule, tool, json.loads(args)):
            return False
        for t, a in self.db.execute("SELECT tool, args FROM actions WHERE status='committed'"):
            if guard_blocks(rule, t, json.loads(a)):
                return False
        self.db.execute("INSERT INTO guards(rule) VALUES(?)", (json.dumps(rule),))
        return True
