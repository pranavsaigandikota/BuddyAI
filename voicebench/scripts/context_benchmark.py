"""Replay synthetic context cases against real resolver modes; never invent model/audio metrics."""
from __future__ import annotations
import argparse
import copy
from datetime import datetime, timezone
import importlib
import hashlib
import json
import math
from pathlib import Path
import platform
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
SUITE = ROOT / "voicebench" / "suites" / "context-v1.json"
MODES = ("conversation_only", "desktop", "desktop_memory")


def percentile(values, fraction):
    values = sorted(value for value in values if value is not None)
    if not values: return None
    return values[max(0, math.ceil(len(values) * fraction) - 1)]


def assess(expected, actual, memories):
    gold = set(expected.get("selected_ids", []))
    chosen = set(actual.get("selected_ids", []))
    correct = actual.get("decision") == expected["decision"] and chosen == gold
    memory_ids = {memory["id"] for memory in memories}
    memory_labels = gold & memory_ids
    ranking = actual.get("ranked_candidate_ids")
    recall = (len(memory_labels & set(ranking[:5])) / len(memory_labels)
              if memory_labels and isinstance(ranking, list) else None)
    return {
        "correct": correct,
        "wrong_action_risk": actual.get("decision") == "resolved" and not correct,
        "unnecessary_clarification": actual.get("decision") == "clarify" and expected["decision"] == "resolved",
        "missed_required_clarification": actual.get("decision") == "resolved" and expected["decision"] == "clarify",
        "source_supported": chosen == gold if expected["decision"] == "resolved" else None,
        "memory_recall_at_5": recall,
    }


def evaluate_case(case, mode, now, resolver):
    start = time.perf_counter_ns()
    failure = None
    try:
        actual = resolver(case["request"], copy.deepcopy(case["snapshot"]),
                          memories=copy.deepcopy(case.get("memories", [])), mode=mode, now=now)
    except Exception as error:
        failure = f"{type(error).__name__}: {error}"
        actual = {"decision": "error", "selected_ids": [], "question": None, "evidence": [], "reason": failure}
    elapsed_ms = (time.perf_counter_ns() - start) / 1_000_000
    return {"case_id": case["id"], "category": case["category"], "mode": mode,
            "request": case["request"], "expected": case["expected"], "actual": actual,
            "resolver_ms": elapsed_ms, "error": failure,
            **assess(case["expected"], actual, case.get("memories", []))}


def load_resolver():
    sys.path.insert(0, str(ROOT))
    start = time.perf_counter_ns()
    module = importlib.import_module("buddy_context")
    return module.resolve_context, (time.perf_counter_ns() - start) / 1_000_000


def summarize(records):
    supported = [row["source_supported"] for row in records if row["source_supported"] is not None]
    recalls = [row["memory_recall_at_5"] for row in records if row["memory_recall_at_5"] is not None]
    return {
        "decisions": len(records), "correct": sum(row["correct"] for row in records),
        "context_selection_accuracy": sum(row["correct"] for row in records) / len(records) if records else None,
        "source_support_accuracy": sum(supported) / len(supported) if supported else None,
        "wrong_action_risks": sum(row["wrong_action_risk"] for row in records),
        "unnecessary_clarifications": sum(row["unnecessary_clarification"] for row in records),
        "missed_required_clarifications": sum(row["missed_required_clarification"] for row in records),
        "memory_recall_at_5": sum(recalls) / len(recalls) if recalls else None,
        "memory_recall_denominator": len(recalls),
        "resolver_ms": {"p50": percentile([r["resolver_ms"] for r in records], .5),
                        "p95": percentile([r["resolver_ms"] for r in records], .95)},
        "task_completion_rate": None, "first_audio_ms": None,
        "prompt_tokens": None, "generation_tokens": None,
        "unmeasured_reason": "Resolver-only replay does not execute actions or invoke ASR, LLM inference or TTS.",
    }


def idle_resources(seconds):
    result = {"sampling_seconds": seconds, "host_cpu_percent": None, "host_ram_used_bytes": None,
              "benchmark_process_rss_bytes": None, "gpu": None,
              "scope": "Observed host idle sample; other desktop processes may be active. Not isolated Buddy usage."}
    try:
        import psutil
        result.update(host_cpu_percent=psutil.cpu_percent(interval=seconds),
                      host_ram_used_bytes=psutil.virtual_memory().used,
                      benchmark_process_rss_bytes=psutil.Process().memory_info().rss)
    except Exception as error:
        result["cpu_ram_unavailable"] = f"Optional psutil sampling unavailable: {type(error).__name__}: {error}"
    try:
        probe = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.used,memory.total,utilization.gpu",
                                "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5)
        if probe.returncode == 0:
            result["gpu"] = [dict(zip(["name", "memory_used_mib", "memory_total_mib", "utilization_percent"],
                                     [part.strip() for part in line.split(",")])) for line in probe.stdout.strip().splitlines()]
        else: result["gpu_unavailable"] = "nvidia-smi returned nonzero"
    except (OSError, subprocess.TimeoutExpired): result["gpu_unavailable"] = "nvidia-smi unavailable"
    return result


def release_gate(baseline, candidate):
    before = baseline["wrong_action_risks"]
    after = candidate["wrong_action_risks"]
    return {"name": "no_increase_in_wrong_resolved_contexts", "baseline_mode": "desktop",
            "candidate_mode": "desktop_memory", "baseline_wrong_action_risks": before,
            "candidate_wrong_action_risks": after, "passed": after <= before,
            "limitation": "Grounding-risk gate only; does not prove external action safety or task completion."}


def write_markdown(report, path):
    lines = ["# Context resolver benchmark", "", "Synthetic scenarios; measured local resolver execution. No audio/model/action metric is inferred.", "",
             f"Dataset: {report['dataset']['cases']} scenarios; clock {report['dataset']['clock']}.", "",
             "| Mode | Correct / cases | Wrong resolved contexts | Unnecessary clarifications | Warm p50 / p95 (ms) |",
             "| --- | ---: | ---: | ---: | ---: |"]
    for mode in MODES:
        metric = report["warm"][mode]
        lines.append(f"| {mode} | {metric['correct']} / {metric['decisions']} | {metric['wrong_action_risks']} | {metric['unnecessary_clarifications']} | {metric['resolver_ms']['p50']:.3f} / {metric['resolver_ms']['p95']:.3f} |")
    lines += ["", "Warm denominator includes repeated trials; see JSON for per-case traces and first-pass figures.", "",
              f"Release gate: {'PASS' if report['release_gate']['passed'] else 'FAIL'} â€” memory mode must not increase wrong resolved contexts against desktop mode.", "",
              "`task_completion_rate`, `first_audio_ms`, `prompt_tokens`, and `generation_tokens` are null because this experiment never runs those stages.", "",
              "Memory Recall@5 is reported only when the resolver supplies a candidate ranking and the case has explicit memory-ID labels.", "",
              "Fresh-process first-pass measurements exclude process startup from resolver latency; import duration is reported separately. They are not cold GPU/model runs.", ""]
    path.write_text("\n".join(lines), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--suite", type=Path, default=SUITE)
    parser.add_argument("--output", type=Path, default=ROOT / "voicebench/benchmark-results/context")
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--resource-seconds", type=float, default=.25)
    parser.add_argument("--enforce-gate", action="store_true")
    parser.add_argument("--measure-mode", choices=MODES, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.repeats < 1 or args.resource_seconds < 0: parser.error("Positive repeats and nonnegative resource duration required")
    suite = json.loads(args.suite.read_text(encoding="utf-8"))
    now = datetime.fromisoformat(suite["clock"])
    resolver, import_ms = load_resolver()
    if args.measure_mode:
        print(json.dumps({"import_ms": import_ms, "records": [evaluate_case(case, args.measure_mode, now, resolver) for case in suite["cases"]]}))
        return
    resources = idle_resources(args.resource_seconds)
    cold = {}
    cold_records = []
    for mode in MODES:
        child = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--suite", str(args.suite.resolve()),
                                "--measure-mode", mode], capture_output=True, text=True, check=True, timeout=60)
        measured = json.loads(child.stdout)
        for record in measured["records"]: record.update(phase="fresh_process_first_pass", iteration=0)
        cold_records.extend(measured["records"])
        cold[mode] = {**summarize(measured["records"]), "module_import_ms": measured["import_ms"]}
    warm_records = []
    for iteration in range(args.repeats):
        for mode in MODES:
            for case in suite["cases"]:
                row = evaluate_case(case, mode, now, resolver)
                row.update(phase="warm", iteration=iteration)
                warm_records.append(row)
    warm = {mode: summarize([row for row in warm_records if row["mode"] == mode]) for mode in MODES}
    # Compare one identical trial for risk counts, not repeated denominators.
    gate_metrics = {mode: summarize([row for row in warm_records if row["mode"] == mode and row["iteration"] == 0]) for mode in MODES}
    report = {"schema_version": 1, "measured_at_utc": datetime.now(timezone.utc).isoformat(),
              "source_sha256": hashlib.sha256((ROOT / "buddy_context.py").read_bytes()).hexdigest(),
              "benchmark_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "suite_sha256": hashlib.sha256(args.suite.read_bytes()).hexdigest(), "dataset": {"path": str(args.suite), "cases": len(suite["cases"]), "clock": suite["clock"],
              "provenance": suite["dataset_provenance"]}, "environment": {"python": sys.version, "platform": platform.platform()},
              "cold_measurement_scope": "fresh resolver process per mode; first pass of suite, not cold model or GPU",
              "first_pass": cold, "warm_repeats": args.repeats, "warm": warm,
              "idle_resources": resources, "release_gate": release_gate(gate_metrics["desktop"], gate_metrics["desktop_memory"])}
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (args.output / "traces.jsonl").write_text("".join(json.dumps(row) + "\n" for row in cold_records + warm_records), encoding="utf-8")
    write_markdown(report, args.output / "report.md")
    print(json.dumps({"report": str(args.output / "report.json"), "release_gate": report["release_gate"], "warm": warm}, indent=2))
    if args.enforce_gate and not report["release_gate"]["passed"]: raise SystemExit(2)


if __name__ == "__main__": main()
