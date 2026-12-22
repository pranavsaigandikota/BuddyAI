"""Private local trace logger: records model, tools, outcome, latency (TTFT & total), and energy use.

Raw logs remain strictly local in ``data/traces.db``. Aggregated stats feed small-model-first
routing and hardware efficiency reporting (intelligence-per-watt).
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from config import DATA_DIR

TRACES_DB = DATA_DIR / "traces.db"


def estimate_energy_wh(duration_s: float, power_watts: float | None = None) -> float:
    """Estimate energy consumption in Watt-hours from duration and GPU/system power."""
    if duration_s <= 0:
        return 0.0
    watts = power_watts if (power_watts is not None and power_watts > 0) else 65.0
    return round((watts * duration_s) / 3600.0, 6)


def sample_gpu_watts() -> float | None:
    """Best-effort live NVIDIA GPU power draw in Watts via nvidia-smi."""
    import subprocess
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=power.draw", "--format=csv,noheader,nounits"],
            text=True,
            timeout=1.5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).strip()
        vals = [float(line.strip()) for line in out.splitlines() if line.strip()]
        return max(vals) if vals else None
    except Exception:
        return None


class TraceLogger:
    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = Path(db_path or TRACES_DB)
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
                CREATE TABLE IF NOT EXISTS traces (
                    trace_id TEXT PRIMARY KEY,
                    ts REAL NOT NULL,
                    category TEXT NOT NULL DEFAULT 'chat',
                    model TEXT NOT NULL,
                    escalated_from TEXT NOT NULL DEFAULT '',
                    tools_json TEXT NOT NULL DEFAULT '[]',
                    outcome TEXT NOT NULL,
                    ttft_ms REAL NOT NULL DEFAULT 0.0,
                    total_ms REAL NOT NULL DEFAULT 0.0,
                    load_ms REAL NOT NULL DEFAULT 0.0,
                    prompt_eval_ms REAL NOT NULL DEFAULT 0.0,
                    tokens_out INTEGER NOT NULL DEFAULT 0,
                    power_watts REAL NOT NULL DEFAULT 65.0,
                    energy_wh REAL NOT NULL DEFAULT 0.0,
                    cause_hint TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_traces_model_cat ON traces(model, category);
                CREATE INDEX IF NOT EXISTS idx_traces_ts ON traces(ts);
                """
            )

    def record(
        self,
        *,
        category: str,
        model: str,
        outcome: str,
        ttft_ms: float = 0.0,
        total_ms: float = 0.0,
        load_ms: float = 0.0,
        prompt_eval_ms: float = 0.0,
        tokens_out: int = 0,
        tools: list[str] | None = None,
        escalated_from: str = "",
        power_watts: float | None = None,
        cause_hint: str = "",
    ) -> str:
        tid = uuid.uuid4().hex[:12]
        watts = power_watts if (power_watts is not None and power_watts > 0) else 65.0
        energy = estimate_energy_wh(total_ms / 1000.0, watts)
        with self._lock, self._conn() as con:
            con.execute(
                """
                INSERT INTO traces (
                    trace_id, ts, category, model, escalated_from, tools_json, outcome,
                    ttft_ms, total_ms, load_ms, prompt_eval_ms, tokens_out,
                    power_watts, energy_wh, cause_hint
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid, time.time(), category, model, escalated_from,
                    json.dumps(tools or []), outcome,
                    round(ttft_ms, 2), round(total_ms, 2), round(load_ms, 2),
                    round(prompt_eval_ms, 2), int(tokens_out),
                    round(watts, 2), energy, cause_hint,
                ),
            )
        return tid

    def routing_stats(self, category: str | None = None) -> list[dict[str, Any]]:
        """Aggregate success rate, p50/p90 TTFT, and energy per model for routing decisions."""
        q = "SELECT model, category, outcome, ttft_ms, total_ms, energy_wh FROM traces"
        params: tuple = ()
        if category:
            q += " WHERE category = ?"
            params = (category,)
        with self._lock, self._conn() as con:
            rows = con.execute(q, params).fetchall()

        grouped: dict[tuple[str, str], list[dict]] = {}
        for r in rows:
            grouped.setdefault((r["model"], r["category"]), []).append(dict(r))

        out: list[dict[str, Any]] = []
        for (model, cat), items in grouped.items():
            n = len(items)
            ok = sum(1 for i in items if i["outcome"] == "success")
            ttfts = sorted(float(i["ttft_ms"]) for i in items if float(i["ttft_ms"]) > 0)
            p50 = ttfts[len(ttfts) // 2] if ttfts else 0.0
            p90 = ttfts[min(len(ttfts) - 1, int(len(ttfts) * 0.9))] if ttfts else 0.0
            avg_wh = sum(float(i["energy_wh"]) for i in items) / n
            out.append({
                "model": model,
                "category": cat,
                "runs": n,
                "success_rate": round(ok / n, 3),
                "p50_ttft_ms": round(p50, 1),
                "p90_ttft_ms": round(p90, 1),
                "avg_energy_wh": round(avg_wh, 6),
            })
        return sorted(out, key=lambda x: (-x["success_rate"], x["p90_ttft_ms"]))

    def recent_traces(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock, self._conn() as con:
            rows = con.execute("SELECT * FROM traces ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]


traces = TraceLogger()
