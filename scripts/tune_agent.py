"""Try agent settings on this PC and keep one only when held-out tasks show it is better.

    python scripts/tune_agent.py --model qwen2.5:3b      try candidates, then decide
    python scripts/tune_agent.py --status                show the active profile and its history
    python scripts/tune_agent.py --rollback              go back to the last known-good profile

Candidates are compared on the "train" tasks. Only the best one meets the "heldout" tasks, once, next to the active
profile. It is promoted when the gain is unlikely to be luck (exact sign test, p < 0.05) and it stays within the time
and memory limits. What can change is limited to agent_profile.LIMITS. Permissions, network policy, the model and
administrator settings are not in that list.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROFILES = Path(os.environ.get("JARVIS_DATA_DIR") or ROOT / "data") / "agent_profiles.json"
sys.path[:0] = [str(ROOT), str(ROOT / "benchmarks")]
CHANGES = [{"temperature": 0.0}, {"temperature": 0.3}, {"strategy": "recheck"}, {"strategy": "team"},
           {"temperature": 0.0, "strategy": "recheck"}]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--model")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--rollback", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="measure and decide, but change nothing")
    ap.add_argument("--train-repeats", type=int, default=2)
    ap.add_argument("--heldout-repeats", type=int, default=6)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--num-ctx", type=int, default=4096)
    ap.add_argument("--max-slowdown", type=float, default=1.5)
    ap.add_argument("--max-ram-growth", type=float, default=1.1)
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()
    if args.status or args.rollback:
        import agent_profile

        if args.rollback:
            print(f"Active profile is now {agent_profile.rollback(PROFILES)}.")
        print(json.dumps(agent_profile.load(PROFILES), indent=2))
        return 0
    if not args.model:
        ap.error("--model is required to tune")

    import run as bench      # moves this process to a temporary data folder, so tuning never touches your chats

    mods = bench.setup(args.num_ctx)
    profiles = mods[0]
    now = profiles.active(PROFILES)
    split = {s: [n for n, (x, _f) in bench.T.TASKS.items() if x == s] for s in ("train", "heldout")}
    arms = {"active": now, **{json.dumps(c): {**now, **c} for c in CHANGES if {**now, **c} != now}}
    print("Comparing candidates on the train tasks")
    train = bench.measure(mods, args.model, arms, split["train"], list(range(args.train_repeats)), args.workers, 120)
    totals = {a: (sum(r["passed"] for r in rows), -sum(r["seconds"] for r in rows)) for a, rows in train.items()}
    best = max((a for a in arms if a != "active"), key=totals.get)
    report = {"environment": bench.environment(args.model, args.num_ctx), "train": {a: bench.summarise(r) for a, r in train.items()}}
    if totals[best][0] <= totals["active"][0]:
        decision = {"accepted": False, "reason": "No candidate did better than the active profile on the train tasks."}
    else:
        print(f"Best candidate: {best}. Deciding on held-out tasks")
        seeds = list(range(1000, 1000 + args.heldout_repeats))
        held = bench.measure(mods, args.model, {"active": now, best: arms[best]}, split["heldout"], seeds, args.workers, 120)
        decision = profiles.gate(held["active"], held[best], max_slowdown=args.max_slowdown, max_ram_growth=args.max_ram_growth)
        report["heldout"] = {a: bench.summarise(r) for a, r in held.items()}
    report["candidate"], report["decision"] = best, decision
    print(json.dumps(decision, indent=2))
    if decision["accepted"] and not args.dry_run:
        vid = profiles.promote(arms[best], {**decision, "model": args.model, "date": time.strftime("%Y-%m-%d")}, PROFILES)
        print(f"Profile {vid} is active. Undo with: python scripts/tune_agent.py --rollback")
    else:
        print("The active profile stays.")
    if args.out:
        args.out.write_text(json.dumps(report, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
