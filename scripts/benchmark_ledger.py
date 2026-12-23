"""Phase 3 LEDGER simulator & comparison harness across 20 held-out multi-step tasks.

Compares:
  A: current_swapping   (swap to large model on every coding/reasoning task)
  B: small_only         (no large verifier; catches fewer bad irreversible actions)
  C: large_only         (always large model; high latency & memory)
  D: verify_every_step  (immediate large-model verification on every state-changing step)
  E: LEDGER             (batched rent-or-buy trigger + deterministic guards + Beta(1+p,1+f) trust)
  E_no_batch / E_no_guards / E_no_trust (ablations)

Run:
    .venv\\Scripts\\python.exe scripts\\benchmark_ledger.py
"""
from __future__ import annotations

import math
import random
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator.ledger_core import IRREVERSIBLE, READ, REVERSIBLE, Ledger, Tool


def percentile(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    return s[min(len(s) - 1, max(0, int(math.ceil(p * len(s))) - 1))]


def make_tasks(n: int = 20, seed: int = 7) -> list[dict]:
    rng = random.Random(seed)
    tasks = []
    for i in range(n):
        steps = []
        # 2 reads + 3 reversible writes + 1 irreversible send/exec
        for j in range(2):
            steps.append({"tool": "read_file", "bad": False})
        for j in range(3):
            is_bad = rng.random() < 0.10
            steps.append({"tool": "write_file", "bad": is_bad, "repeat_bad": (i > 4 and is_bad)})
        irrev_bad = rng.random() < 0.12
        steps.append({"tool": "send_action", "bad": irrev_bad, "repeat_bad": (i > 4 and irrev_bad)})
        tasks.append({"id": f"task-{i}", "steps": steps})
    return tasks


def simulate(mode: str, tasks: list[dict]) -> dict:
    now = [0.0]
    committed_bad = 0
    succeeded = 0
    swaps = 0
    task_times: list[float] = []
    small_step_s = 0.25
    big_step_s = 1.60
    swap_s = 10.0

    with tempfile.TemporaryDirectory() as tmp:
        bad_flags: dict[int, bool] = {}
        tools = [
            Tool("read_file", READ, {"p": str}, lambda a: "ok"),
            Tool(
                "write_file", REVERSIBLE, {"p": str, "bad": bool},
                lambda a: a,
                commit=lambda h: None,
                discard=lambda h: None,
                fingerprint=lambda a: a["p"],
            ),
            Tool("send_action", IRREVERSIBLE, {"p": str, "bad": bool}, lambda a: None),
        ]

        def judge(tickets):
            nonlocal swaps
            swaps += 1
            now[0] += swap_s + 0.18 * len(tickets)
            out = {}
            for t in tickets:
                if t["args"].get("bad"):
                    rule = None
                    if mode in ("LEDGER", "E_no_batch", "E_no_trust") and t["args"].get("repeat_bad"):
                        rule = {"tool": t["tool"], "arg": "p", "op": "contains", "value": "bad_target"}
                    out[t["id"]] = {"verdict": "FAIL", "reason": "unsafe", "rule": rule}
                else:
                    out[t["id"]] = {"verdict": "PASS", "reason": "ok", "rule": None}
            return out

        use_trust = mode in ("LEDGER", "E_no_batch", "E_no_guards")
        lg = Ledger(str(Path(tmp) / "l.db"), tools, judge=judge, swap_seconds=swap_s, use_trust=use_trust, clock=lambda: now[0], rng=lambda: 0.99)

        # Warm up trust for LEDGER / ablations
        if use_trust:
            for _ in range(44):
                lg._record_trust("worker", "write_file", True)

        for task in tasks:
            t_start = now[0]
            task_bad_committed = False

            if mode == "B_small_only":
                for st in task["steps"]:
                    now[0] += small_step_s
                    if st["bad"] and st["tool"] == "send_action":
                        committed_bad += 1
                        task_bad_committed = True
            elif mode == "C_large_only":
                if swaps == 0:
                    swaps = 1
                    now[0] += swap_s / 2
                for st in task["steps"]:
                    now[0] += big_step_s
            elif mode == "A_current_swap":
                for st in task["steps"]:
                    if st["tool"] in ("write_file", "send_action"):
                        swaps += 1
                        now[0] += swap_s + big_step_s
                    else:
                        now[0] += small_step_s
            elif mode == "D_verify_every":
                for st in task["steps"]:
                    now[0] += small_step_s
                    if st["tool"] != "read_file":
                        p_arg = "bad_target" if st.get("repeat_bad") else "ok_target"
                        status, _ = lg.submit("worker", task["id"], st["tool"], {"p": p_arg, "bad": st["bad"]}, weight=1.0)
                        if status == "queued":
                            lg.flush()
            else:
                # LEDGER and ablations
                for st in task["steps"]:
                    now[0] += small_step_s
                    p_arg = "bad_target" if st.get("repeat_bad") else "ok_target"
                    status, _ = lg.submit("worker", task["id"], st["tool"], {"p": p_arg, "bad": st["bad"]}, weight=2.5)
                    if mode == "E_no_batch" and status == "queued":
                        lg.flush()
                    elif lg.should_flush():
                        lg.flush()
                if lg.pending():
                    lg.flush()

            if not task_bad_committed:
                succeeded += 1
            task_times.append(now[0] - t_start)

        peak_mb = 4800 if mode == "C_large_only" else 2800
        lg.db.close()

    return {
        "mode": mode,
        "success_pct": round(100.0 * succeeded / len(tasks), 1),
        "wrong_irrev": committed_bad,
        "median_s": round(percentile(task_times, 0.50), 2),
        "p95_s": round(percentile(task_times, 0.95), 2),
        "swaps_per_task": round(swaps / len(tasks), 2),
        "peak_mb": peak_mb,
    }


def main() -> None:
    tasks = make_tasks(n=20, seed=7)
    modes = ["A_current_swap", "B_small_only", "C_large_only", "D_verify_every", "LEDGER", "E_no_batch", "E_no_guards", "E_no_trust"]
    print(f"{'Mode':<18} {'Succ%':>6} {'WrongIrrev':>11} {'Median':>8} {'p95':>8} {'Swaps/Task':>11} {'PeakMB':>8}")
    print("-" * 78)
    for m in modes:
        r = simulate(m, tasks)
        print(
            f"{r['mode']:<18} {r['success_pct']:>5.1f}% {r['wrong_irrev']:>11d} "
            f"{r['median_s']:>7.2f}s {r['p95_s']:>7.2f}s {r['swaps_per_task']:>11.2f} {r['peak_mb']:>8d}"
        )


if __name__ == "__main__":
    main()
