"""Run Buddy on LRAB, a public benchmark of long file and coding jobs made by the authors of another agent, Mingbird.

    git clone https://github.com/Mingbird/Mingbird-agent
    python benchmarks/lrab.py --lrab Mingbird-agent/bench/lrab --set tasks_heldout --model qwen3.5:4b --out result.json

Tasks, fixtures and the scorer are theirs and unchanged (https://arxiv.org/abs/2611.21407). Scores use only their
deterministic checks, not a judge model. As in their study, the context is 32,768 tokens, temperature is 0, thinking is off, and a job that runs out of time scores zero.

Buddy's own agent loop and tools do the work, with one difference that can only cost points: commands are limited to
Python, and those scripts may not use the network, start other programs or write outside the task folder.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

import run as bench      # sets up an isolated data folder
import share_gpu

GUARD = Path(__file__).resolve().parent / "lrab_guard"
WEB = frozenset({"web_search", "read_webpage"})
PATH_KEYS = ("path", "folder", "source", "destination")


def python_command(command: str, folder: Path) -> str:
    """Stands in for run_powershell: runs Python commands in the task folder and nothing else."""
    cmd = re.sub(r"^\s*(?:cd|Set-Location)\s+[^;&]+(?:;|&&)\s*", "", command.strip()).replace("2>&1", "").strip()
    try:
        parts = [p[1:-1] if len(p) > 1 and p[0] == p[-1] and p[0] in "\"'" else p for p in shlex.split(cmd, posix=False)]
    except ValueError as e:
        return f"Command failed (exit code 1).\n{e}"
    target = None
    if ">" in parts[:-1]:
        at = parts.index(">")
        parts, target = parts[:at], folder / parts[at + 1]
    exe = parts[0].lower().removesuffix(".exe") if parts else ""
    if exe == "pytest":
        parts = ["python", "-m", *parts]
    elif exe not in ("python", "python3", "py"):
        return "Command failed (exit code 1).\nOnly Python commands work here, for example: python script.py. Use the file tools for the rest."
    for p in parts[1:]:
        if not p.startswith("-") or p in ("-c", "-m"):
            break
        if not p.startswith("--") and set(p) & set("IESs"):
            return "Command failed (exit code 1).\nThe Python options -I, -E, -S and -s are not available here."
    if any(p in ("|", ";", "&&", ">>", "<") for p in parts):
        return "Command failed (exit code 1).\nRun one plain Python command at a time, without pipes or chaining."
    try:
        r = subprocess.run([sys.executable, *parts[1:]], cwd=folder, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=120, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return "The command took longer than 120 seconds and was stopped."
    if target is not None and target.resolve().is_relative_to(folder):
        target.write_text(r.stdout, encoding="utf-8")
    out = (r.stdout + ("\n" + r.stderr if r.stderr.strip() else "")).strip()
    return f"{'Command exited successfully' if r.returncode == 0 else 'Command failed'} (exit code {r.returncode}).\n{out[:14000]}".rstrip()


def run_task(ui, pc_tools, profile: dict, model: str, task: dict, lrab: Path, folder: Path, minutes: float, floor_mb: int) -> dict | None:
    """One task. None means it stopped early to give the GPU back."""
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    folder = folder.resolve()
    for rel in task.get("fixtures", []):
        src = lrab / rel
        (shutil.copytree if src.is_dir() else shutil.copy2)(src, folder / src.name)
    pc_tools.DEFAULT_WORK_DIR = folder
    os.environ["LRAB_GUARD_ROOT"] = str(folder)
    trace, t0 = [], time.perf_counter()

    def tool(name, args, **kw):
        args = dict(args or {})
        if name == "run_powershell":
            result = python_command(str(args.get("command") or ""), folder)
        elif name in bench.FILE_TOOLS or name in WEB:
            for k in PATH_KEYS:
                if args.get(k):
                    p = Path(str(args[k]))
                    p = (p if p.is_absolute() else folder / p).resolve()
                    if not p.is_relative_to(folder):
                        result = f"Access denied: {args[k]} is outside the work folder {folder}."
                        break
                    args[k] = str(p)
            else:
                result = REAL_RUN(name, args, **kw)
        else:
            result = f"{name} is not available."
        trace.append({"at": round(time.perf_counter() - t0), "tool": name, "args": json.dumps(args, ensure_ascii=False)[:400], "result": str(result)[:300]})
        return result

    pc_tools.run = tool
    import cloud_brain

    def listening(body, use_cloud):
        said = ""
        for chunk in REAL_STREAM(body, use_cloud):
            said += (chunk.get("message") or {}).get("content") or ""
            yield chunk
        if said.strip():
            trace.append({"at": round(time.perf_counter() - t0), "tool": "(says)", "args": said.strip()[:300], "result": ""})

    cloud_brain.chat_stream = listening

    yielded = False

    def attempt(seconds: float) -> tuple[str, bool]:
        nonlocal yielded

        class Host:
            stream_started = stream_chunk = stream_finished = bench._Signal()
            jarvis = None
            cancel: set = set()

            def _approved(self, *_a) -> str:
                return "once"

        host = Host()
        host.cancel = set()
        timer = threading.Timer(seconds, host.cancel.add, ("lrab",))
        timer.start()
        bot = {"id": "b", "name": "Buddy", "model": model, "pc_access": True, "tools": bench.FILE_TOOLS | WEB | {"run_powershell"}}
        try:
            with share_gpu.Yield(lambda: host.cancel.add("lrab"), floor_mb) as watch:
                answer = ui.WorkspaceWindow._stream_once(host, "lrab", bot, "You are Buddy, a helpful assistant.",
                                                         [{"role": "user", "content": task["prompt"]}], [], None, False, None, profile)
            yielded = yielded or watch.fired
        finally:
            timer.cancel()
        return answer, "lrab" in host.cancel

    budget, kill = minutes * 60, task.get("kill_at_pct")
    answer, late = attempt(budget * kill / 100 if kill else budget)
    if yielded:
        return None
    resumed = bool(kill and late)
    if resumed:                                      # their protocol: stop the job half way, then start the same request again
        answer, late = attempt(budget - (time.perf_counter() - t0))
    if yielded:
        return None
    return {"seconds": round(time.perf_counter() - t0), "timed_out": late, "resumed": resumed, "answer": answer[:600], "trace": trace}


def main() -> int:
    global REAL_RUN, REAL_STREAM
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--lrab", type=Path, required=True, help="the bench/lrab folder of a Mingbird-agent checkout")
    ap.add_argument("--set", default="tasks", choices=["tasks", "tasks_heldout"], help="tasks is for development")
    ap.add_argument("--only", default="", help="comma-separated task ids")
    ap.add_argument("--model", required=True)
    ap.add_argument("--shard", default="0/1", help="run every n-th task, e.g. 0/3, to split work over processes")
    ap.add_argument("--work", type=Path, help="keep the task folders here")
    ap.add_argument("--profile", default='{"temperature": 0.0, "think": "off"}')
    ap.add_argument("--max-minutes", type=float, default=1e9, help="shorten the time limit of every task")
    ap.add_argument("--room-mb", type=int, default=9000, help="start a task only when this much GPU memory is free")
    ap.add_argument("--floor-mb", type=int, default=3000, help="stop, unload the model and wait when less than this is free")
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    lrab = a.lrab.resolve()
    os.environ["JARVIS_NUM_CTX"] = "32768"
    import agent_profile
    import cloud_brain
    import net_policy
    import pc_tools
    import workspace_ui

    pc_tools._save_routing_cfg({"auto_route": False})
    pc_tools.enforce_vram_budget = lambda *_a, **_k: None
    REAL_RUN, REAL_STREAM = pc_tools.run, cloud_brain.chat_stream
    net_policy.install()
    temp = bench.WORK / "tmp"
    temp.mkdir()
    # Every Python process started from here on, by the model or by the scorer, loads the guard.
    os.environ.update(PYTHONPATH=str(GUARD), LRAB_GUARD_TEMP=str(temp), TEMP=str(temp), TMP=str(temp), MPLCONFIGDIR=str(temp), MPLBACKEND="Agg",
                      PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    sys.path.insert(0, str(lrab / "scoring"))
    from score_task import score_task

    profile = agent_profile.validate(json.loads(a.profile))
    files = {json.loads(f.read_text(encoding="utf-8"))["id"]: f for f in sorted((lrab / a.set).glob("*/*.json"))}
    k, n = map(int, a.shard.split("/"))
    ids = [i for i in files if not a.only or i in a.only.split(",")][k::n]
    rows = []
    for i in ids:
        task = json.loads(files[i].read_text(encoding="utf-8"))
        folder = (a.work or bench.WORK / "lrab") / i
        row, stops = None, 0
        while row is None:
            if stops or not rows:
                share_gpu.wait_for_room(a.room_mb)
            row = run_task(workspace_ui, pc_tools, profile, a.model, task, lrab, folder,
                           min(a.max_minutes, task.get("max_wall_minutes", 60)), a.floor_mb)
            if row is None:
                stops += 1
                pc_tools._ollama("/api/generate", {"model": a.model, "keep_alive": 0})
                print(f"{i} gave the GPU back to another program; will start this task again", flush=True)
        row["restarts"] = stops
        score = score_task(str(files[i]), str(folder.resolve()), judge=False)
        row = {"task": i, "score": 0.0 if row["timed_out"] else score["total"], "raw_score": score["total"], **row,
               "checks": [d for d in score["milestone_details"] + score["final_details"] if d["score"] < 1]}
        rows.append(row)
        print(f"{i} {row['score']:.3f} {row['seconds']}s {sum(t['tool'] != '(says)' for t in row['trace'])} steps{' TIMED OUT' if row['timed_out'] else ''}", flush=True)
        if a.out:
            a.out.parent.mkdir(parents=True, exist_ok=True)
            a.out.write_text(bench.anonymous(json.dumps({"environment": bench.environment(a.model, 32768), "set": a.set, "profile": profile, "runs": rows}, indent=1)), encoding="utf-8")
    print(f"mean {statistics.mean(r['score'] for r in rows):.3f} over {len(rows)} tasks")
    return 0


if __name__ == "__main__":
    sys.exit(main())
