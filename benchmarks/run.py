"""Measure task success, time and memory of Buddy's real agent loop on this PC.

    python benchmarks/run.py --model qwen2.5:3b                       compare single, recheck and team
    python benchmarks/run.py --model qwen2.5:1.5b --cpu-threads 4     the same without the GPU, on 4 threads

The run drives ``WorkspaceWindow._stream_once``, the code the app uses, with its own data folder and offline mode on. The
model gets file tools only, every path must stay inside a temporary folder, and there is no shell. Start Ollama and
pull the model first. Use --workers above 1 only for success rates: parallel runs slow each other down.
"""
from __future__ import annotations

import argparse
import itertools
import json
import math
import os
import platform
import random
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(Path(__file__).resolve().parent)]
_TMP = tempfile.TemporaryDirectory(prefix="buddy-bench-", ignore_cleanup_errors=True)
WORK = Path(_TMP.name).resolve()
os.environ["JARVIS_DATA_DIR"] = str(WORK / "data")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import tasks as T  # noqa: E402

FILE_TOOLS = frozenset({"list_folder", "read_file", "write_file", "append_text", "edit_file", "set_value", "move_path", "copy_path", "delete_path", "find_files", "search_text"})
_local = threading.local()
_jobs = itertools.count(1)


def setup(num_ctx: int):
    os.environ["JARVIS_NUM_CTX"] = str(num_ctx)
    import agent_profile
    import net_policy
    import pc_tools
    import workspace_ui

    net_policy.install()
    net_policy._current = net_policy.NetworkPolicy(True, "Benchmark run.")
    pc_tools._save_routing_cfg({"auto_route": False})      # one model per run
    pc_tools.enforce_vram_budget = lambda *_a, **_k: None  # a parallel run must not unload another's model
    real_run = pc_tools.run

    def confined(name, args, **kw):
        _local.calls = getattr(_local, "calls", 0) + 1
        if name not in FILE_TOOLS:
            return f"{name} is not available."
        for key in ("path", "folder", "source", "destination"):
            if key in (args or {}):
                raw = str(args[key] or "")
                p = Path(raw) if Path(raw).is_absolute() else _local.root / raw
                if not p.resolve().is_relative_to(_local.root):
                    return f"Access denied: {raw} is outside the work folder {_local.root}."
                args = {**args, key: str(p.resolve())}
        if name in ("find_files", "search_text") and not (args or {}).get("folder"):
            args = {**(args or {}), "folder": str(_local.root)}
        return real_run(name, args, **kw)

    def traced(name, args, **kw):
        result = confined(name, args, **kw)
        _local.trace.append({"tool": name, "args": json.dumps(args, ensure_ascii=False).replace(json.dumps(str(_local.root))[1:-1], "<work>")[:300],
                             "result": str(result).replace(str(_local.root), "<work>")[:200]})
        return result

    pc_tools.run = traced
    return agent_profile, workspace_ui


class _Signal:
    def emit(self, *_a) -> None:
        pass


def run_one(mods, model: str, task: str, seed: int, values: dict, timeout_s: float) -> dict:
    agent_profile, ui = mods
    profile = agent_profile.validate(values)
    root = WORK / f"job{next(_jobs)}"      # short, like a real folder, and it does not give the task away
    case = T.build(task, seed, root)
    _local.root, _local.calls, _local.trace = root, 0, []

    class Host:
        stream_started = stream_chunk = stream_finished = _Signal()
        jarvis = None
        cancel: set = set()

        def _approved(self, *_a) -> str:
            return "once"

    host, key = Host(), f"bench-{time.time_ns()}"
    host.cancel = set()
    timer = threading.Timer(timeout_s, host.cancel.add, (key,))
    timer.start()
    bot = {"id": "bench", "name": "Buddy", "model": model, "pc_access": True, "tools": FILE_TOOLS}
    history = [{"role": "user", "content": case.prompt}]
    t0, answer, error = time.perf_counter(), "", ""

    def turn(b, h, label=None):
        return ui.WorkspaceWindow._stream_once(host, key, b, "You are Buddy, a helpful assistant.", h, [], label, False, None, profile)

    try:
        answer = agent_profile.run_strategy(profile["strategy"], bot, history, turn, stopped=lambda: key in host.cancel)
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
    seconds = time.perf_counter() - t0
    timer.cancel()
    try:
        passed = bool(case.check(answer)) and key not in host.cancel and not error
    except OSError as e:
        passed, error = False, f"check: {e}"
    return {"task": task, "at": (t0, t0 + seconds), "split": T.TASKS[task][0], "seed": seed, "passed": passed, "seconds": round(seconds, 2), "tool_calls": _local.calls,
            "timed_out": key in host.cancel, "error": error, "answer": answer.replace(str(root), "<work>")[:400], "trace": _local.trace}


class Memory:
    """Peak resident memory of Ollama's processes plus this one, sampled four times a second."""

    def __init__(self, port: int) -> None:
        import psutil

        self.psutil, self.samples, self._stop = psutil, [], threading.Event()
        owners = {c.pid for c in psutil.net_connections("tcp") if c.status == "LISTEN" and c.laddr and c.laddr.port == port and c.pid}
        self.roots = [psutil.Process(p) for p in owners] + [psutil.Process()]

    def sample(self) -> int:
        total = 0
        for proc in self.roots:
            try:
                for p in [proc, *proc.children(recursive=True)]:
                    total += p.memory_info().rss
            except self.psutil.Error:
                continue
        self.samples.append((time.perf_counter(), total))
        return total

    def peak_mb(self, start: float, end: float) -> int:
        """Highest sample during one run. Runs shorter than the interval use the nearest samples around them."""
        return round(max((v for t, v in self.samples if start - 0.3 <= t <= end + 0.3), default=self.sample()) / 1048576)

    def __enter__(self):
        self._t = threading.Thread(target=lambda: [self.sample() for _ in iter(lambda: self._stop.wait(0.25), True)], daemon=True)
        self._t.start()
        return self

    def __exit__(self, *_e) -> None:
        self._stop.set()
        self._t.join(2)


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if not n:
        return 0.0, 1.0
    p, d = k / n, 1 + z * z / n
    mid, half = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (mid - half) / d), min(1.0, (mid + half) / d)


def summarise(rows: list[dict]) -> dict:
    k, n = sum(r["passed"] for r in rows), len(rows)
    secs = sorted(r["seconds"] for r in rows)
    lo, hi = wilson(k, n)
    return {"passed": k, "runs": n, "success": round(k / n, 3), "ci95": [round(lo, 3), round(hi, 3)],
            "median_s": round(statistics.median(secs), 2), "p90_s": round(secs[min(n - 1, math.ceil(0.9 * n) - 1)], 2),
            "peak_ram_mb": max(r["peak_ram_mb"] for r in rows), "tool_calls": round(statistics.mean(r["tool_calls"] for r in rows), 1)}


def measure(mods, model: str, arms: dict[str, dict], names: list[str], seeds: list[int], workers: int, timeout_s: float) -> dict[str, list[dict]]:
    import pc_tools
    from config import LLM

    port = int(LLM.host.rsplit(":", 1)[-1])
    pc_tools._ollama("/api/generate", {"model": model, "keep_alive": "10m"})       # load once, outside the timing
    # Take turns within every task, in shuffled order, so other programs on the PC slow all strategies alike.
    jobs = []
    for s in seeds:
        for t in names:
            jobs += [(a, t, s) for a in random.Random(f"{t}:{s}").sample(list(arms), len(arms))]
    with Memory(port) as mem, ThreadPoolExecutor(workers) as pool:
        rows = []
        for (arm, *_), r in zip(jobs, pool.map(lambda j: run_one(mods, model, j[1], j[2], arms[j[0]], timeout_s), jobs)):
            rows.append(r)
            print(f"  {len(rows)}/{len(jobs)} {arm} {r['task']} {'pass' if r['passed'] else 'timeout' if r['timed_out'] else 'fail'} {r['seconds']}s",
                  file=sys.stderr, flush=True)
        time.sleep(0.4)
    out: dict[str, list[dict]] = {a: [] for a in arms}
    for (arm, _t, _s), r in zip(jobs, rows):
        r["peak_ram_mb"] = mem.peak_mb(*r.pop("at"))
        out[arm].append(r)
    for arm in arms:
        s = summarise(out[arm])
        print(f"{arm:<16} {s['passed']:>3}/{s['runs']:<3} success {s['success']:.0%} (95% CI {s['ci95'][0]:.0%}-{s['ci95'][1]:.0%})  "
              f"median {s['median_s']}s  p90 {s['p90_s']}s  RAM {s['peak_ram_mb']} MB", flush=True)
    return out


def environment(model: str, num_ctx: int) -> dict:
    import hw_setup
    import pc_tools

    s = hw_setup.detect_specs()
    commit = subprocess.run(["git", "describe", "--always", "--dirty"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    tag = next((m for m in pc_tools._ollama("/api/tags")["models"] if m["name"] in (model, f"{model}:latest")), {})
    loaded = next((m for m in pc_tools._ollama("/api/ps")["models"] if m["name"] in (model, f"{model}:latest")), {})
    return {"date": time.strftime("%Y-%m-%d"), "buddy": commit, "python": platform.python_version(), "os": platform.platform(),
            "cpu": s.cpu_name, "logical_cpus": s.cpu_cores, "ram_gb": s.ram_gb, "gpu": s.gpu_name, "vram_gb": s.vram_gb,
            "ollama": pc_tools._ollama("/api/version")["version"], "model": model, "digest": tag.get("digest", "")[:12],
            "quantization": (tag.get("details") or {}).get("quantization_level", ""), "num_ctx": num_ctx,
            "model_on_gpu_mb": round((loaded.get("size_vram") or 0) / 1048576)}


def load_now() -> dict:
    """What else this PC was doing before the run. Busy numbers here mean the times are upper bounds."""
    import psutil

    try:
        gpu = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu,memory.used", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5).stdout.split(",")
        gpu_pct, gpu_mb = int(gpu[0]), int(gpu[1])
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        gpu_pct = gpu_mb = None
    return {"cpu_pct": psutil.cpu_percent(1.0), "free_ram_gb": round(psutil.virtual_memory().available / 1073741824, 1),
            "gpu_pct": gpu_pct, "gpu_mb": gpu_mb}


def cpu_model(model: str, threads: int) -> str:
    """A copy of ``model`` that stays off the GPU. It shares the weights, so it needs no extra disk space."""
    import pc_tools

    name = f"buddy-cpu{threads}-{model.replace(':', '-')}"
    pc_tools._ollama("/api/create", {"model": name, "from": model, "parameters": {"num_gpu": 0, "num_thread": threads}, "stream": False})
    return name


def anonymous(text: str) -> str:
    """Take your Windows user name out of paths, so a result file can be shared."""
    return re.sub(rf"(Users(?:\\\\+|/)){re.escape(Path.home().name)}", r"\1user", text, flags=re.I)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--model", required=True)
    ap.add_argument("--strategies", default="single,recheck,team")
    ap.add_argument("--set", default="{}", help='profile settings shared by all strategies, as JSON, e.g. {"tools":"lean"}')
    ap.add_argument("--tasks", default="all", help="all, train, heldout or a comma-separated list")
    ap.add_argument("--repeats", type=int, default=2)
    ap.add_argument("--first-seed", type=int, default=0, help="use seeds nobody has looked at when you check a fix")
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--num-ctx", type=int, default=4096)
    ap.add_argument("--cpu-threads", type=int, default=0)
    ap.add_argument("--timeout", type=float, default=120)
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()
    mods = setup(args.num_ctx)
    background = load_now()
    model = cpu_model(args.model, args.cpu_threads) if args.cpu_threads else args.model
    names = [n for n, (split, _f) in T.TASKS.items() if args.tasks in ("all", split) or n in args.tasks.split(",")]
    shared = json.loads(args.set)
    arms = {s: {**shared, "strategy": s} for s in args.strategies.split(",")}
    t0 = time.perf_counter()
    rows = measure(mods, model, arms, names, list(range(args.first_seed, args.first_seed + args.repeats)), args.workers, args.timeout)
    report = {"environment": {**environment(model, args.num_ctx), "cpu_threads": args.cpu_threads or None, "load_before": background}, "workers": args.workers,
              "settings": arms, "summary": {a: summarise(r) for a, r in rows.items()},
              "against_single": {a: mods[0].gate(rows["single"], r) for a, r in rows.items() if a != "single" and "single" in rows},
              "runs": rows}
    for arm, g in report["against_single"].items():
        print(f"{arm} vs single: {g['wins']} better, {g['losses']} worse, p={g['p']}, {g['slowdown']}x time")
    print(f"finished in {time.perf_counter() - t0:.0f}s")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(anonymous(json.dumps(report, indent=1)), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
