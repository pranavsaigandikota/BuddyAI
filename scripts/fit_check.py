"""Find the model and placement that work best on this PC, by giving each one real file tasks.

    python scripts/fit_check.py                                   test the installed chat models
    python scripts/fit_check.py --models gpt-oss:20b,qwen2.5:3b   test these
    python scripts/fit_check.py --apply                           and use the winner for chat from now on
    python scripts/fit_check.py --undo                            go back to the model used before

A model calculator guesses from sizes. This runs Buddy's own agent on temporary files, checks the files afterwards,
and counts a setup only by what it finished and how long that took on this PC, with whatever else is running.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.environ.get("JARVIS_DATA_DIR") or ROOT / "data")
sys.path[:0] = [str(ROOT), str(ROOT / "benchmarks")]
PLACEMENTS = {"auto": {}, "cpu": {"num_gpu": 0}}


def _routing(update: dict | None = None) -> dict:
    """Buddy's own model settings. Read before the benchmark moves this process to a temporary data folder."""
    import pc_tools

    if update:
        pc_tools._save_routing_cfg(update)
    return pc_tools._routing_cfg()


def _setups(models: list[str], placements: list[str], need) -> tuple[list[tuple[str, str]], list[str]]:
    """Setups worth testing, and why the others were left out."""
    keep, skipped = [], []
    for m in models:
        room = need(m)
        for p in placements:
            if p == "cpu" and room["ram"] < room["need"]:
                skipped.append(f"{m} without the graphics card needs {room['need']:.1f} GB of memory; {room['ram']:.1f} GB is free")
            elif p == "auto" and room["ram"] + room["gpu"] < room["need"]:
                skipped.append(f"{m} needs {room['need']:.1f} GB in total; {room['ram'] + room['gpu']:.1f} GB is free")
            elif p == "auto" and room["gpu"] < 0.5:
                skipped.append(f"{m} (auto) is the same as cpu here, because no graphics memory is free")
            else:
                keep.append((m, p))
    return keep, skipped


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--models", help="comma-separated; default: every installed chat model that can use tools")
    ap.add_argument("--placements", default="auto,cpu")
    ap.add_argument("--think", default="auto,low", help="thinking levels to try for gpt-oss models")
    ap.add_argument("--tasks", default="all", help="all, train, heldout or a comma-separated list")
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--first-seed", type=int, default=0)
    ap.add_argument("--max-seconds", type=float, default=30, help="how long you would wait for a typical task")
    ap.add_argument("--minutes", type=float, default=6, help="most time to spend on one setup")
    ap.add_argument("--num-ctx", type=int, default=4096)
    ap.add_argument("--apply", action="store_true", help="use the winner for chat")
    ap.add_argument("--undo", action="store_true")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()
    before = _routing()
    if args.undo:
        old = before.get("chat_model_before_fit")
        print(f"Chat model is {_routing({'chat_model': old, 'chat_model_before_fit': None, 'fit_test': None})['chat_model']} again." if old else "Nothing to undo.")
        return 0

    import pc_tools

    real_file = pc_tools.RESEARCH_FILE
    import run as bench

    mods = bench.setup(args.num_ctx)            # temporary data folder, offline, and paths confined to it
    import auto_runtime
    import fit

    if args.models:
        models = args.models.split(",")
    else:
        models = [m["name"] for m in pc_tools._ollama("/api/tags")["models"]
                  if "tools" in (pc_tools._ollama("/api/show", {"model": m["name"]}).get("capabilities") or [])]
    names = [n for n, (split, _f) in bench.T.TASKS.items() if args.tasks in ("all", split) or n in args.tasks.split(",")]
    seeds = range(args.first_seed, args.first_seed + args.repeats)
    setups, skipped = _setups(models, args.placements.split(","), fit._room)
    for line in skipped:
        print(f"skipped  {line}")
    results = []
    runs = [(m, p, think) for m, p in setups for think in (args.think.split(",") if m.startswith("gpt-oss") else ["auto"])]
    for model, place, think in runs:
        fit.fitter.pin(model, PLACEMENTS[place])
        rows, end = [], time.monotonic() + args.minutes * 60
        try:
            pc_tools._ollama("/api/chat", {"model": model, "messages": [], "options": {"num_ctx": args.num_ctx, **PLACEMENTS[place]}, "keep_alive": "5m"})
        except Exception as e:
            print(f"failed   {model} ({place}) did not start: {e}", flush=True)
            continue
        for s in seeds:
            for t in names:
                if time.monotonic() < end:
                    r = bench.run_one(mods, model, t, s, {"think": think}, args.max_seconds * 4)
                    rows.append(r)
                    print(f"  {model} {place} {think} {t} {'pass' if r['passed'] else 'timeout' if r['timed_out'] else 'fail'} {r['seconds']}s {r['error'][:80]}", file=sys.stderr, flush=True)
        on = fit._placement(model)
        fit.fitter.pin(model, None)
        auto_runtime._unload_model_sync(auto_runtime.LLM.host, model)
        if not rows:
            continue
        median = statistics.median(r["seconds"] for r in rows)
        results.append({"name": f"{model} ({place}{', low thinking' if think == 'low' else ''})", "model": model, "placement": place, "think": think, "median_s": median, "complete": len(rows) == len(names) * len(seeds),
                        "gpu_gb": round(on.get("gpu", 0), 1), "size_gb": round(on.get("size", 0), 1), "runs": rows})
        k = sum(r["passed"] for r in rows)
        lo, hi = bench.wilson(k, len(rows))
        print(f"{model:<24} {place:<5} {'low' if think == 'low' else '':<4}{k:>3}/{len(rows):<3} 95% {lo:.0%}-{hi:.0%}  median {median:.1f}s  graphics memory {on.get('gpu', 0):.1f} GB"
              + ("" if results[-1]["complete"] else "  (ran out of time, not eligible)"), flush=True)
    done = [r for r in results if r["complete"]]
    best, why = fit.choose(done, args.max_seconds) if done else (None, "No setup finished every task in the time given. Allow more with --minutes.")
    print(f"\nBest here: {best['name']}. {why}" if best else f"\nNo change. {why}")
    if args.out:
        args.out.write_text(bench.anonymous(json.dumps({"load_before": bench.load_now(), "num_ctx": args.num_ctx, "results": results, "best": best and best["name"], "why": why}, indent=1)), encoding="utf-8")
    if best and args.apply:
        pc_tools.RESEARCH_FILE = real_file
        old = before.get("chat_model") or auto_runtime.LLM.model
        _routing({"chat_model": best["model"], "chat_model_before_fit": old, "fit_test": {
            "model": best["model"], "placement": best["placement"], "think": best["think"], "passed": sum(r["passed"] for r in best["runs"]), "runs": len(best["runs"]),
            "median_s": best["median_s"], "date": time.strftime("%Y-%m-%d"), "fingerprint": fit.fingerprint(best["model"])}})
        print(f"Buddy will use {best['model']} for chat. Undo with: python scripts/fit_check.py --undo")
    return 0


if __name__ == "__main__":
    sys.exit(main())
