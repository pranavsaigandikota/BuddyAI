# Context evaluation: demonstrate the cost and benefit of grounding

## What this experiment measures

The original `buddy-v1.json` 30-case tool suite stays unchanged. `context-v1.json` is a separate, hand-authored **34-scenario development regression set**. Each scenario has a conversation prelude, a scored final request, source-stamped context items, optional memories and one expected context outcome. The same ground-truth target applies to all three modes:

1. `conversation_only`: conversational evidence only.
2. `desktop`: conversation plus current desktop observations.
3. `desktop_memory`: desktop plus eligible local memory candidates and heuristic ranking.

Using one target prevents making the limited baseline look correct simply by relaxing its expected answer. A safe clarification can still fail the accuracy target when the referent should have been resolvable. Failures remain in the trace; labels are not rewritten to flatter the implementation.

The prelude and source evidence are synthetic and explicit. Camera items contain an annotated description; this tests routing and grounding, **not** image perception. The benchmark calls the real `buddy_context.resolve_context` implementation and records its actual execution time. It does not run the language model, microphones, speech synthesis, reminder confirmation or workspace restoration.

This inspectable suite may inform fixes, so it is **not an untouched held-out dataset**. Before claiming generalization, freeze the policy, author a new unseen split, and evaluate once. No trained reranker exists here: retrieval and ranking are the transparent heuristic baseline. Collect relevance labels and hard negatives from user-approved examples before training anything.

## Coverage and scoring

The scenarios cover active terminal errors, browser pages, selected evidence, two equally plausible errors, explicitly named errors, project boundaries, app switches, expired observations, missing timestamps, missing camera data, competing spoken and visual context, cross-session recall, deletion and revision supersession. Conversation preludes test that generic acknowledgements are not mistaken for actionable references.

`context_selection_accuracy` requires both the correct decision and the exact source IDs. `source_support_accuracy` checks the selected IDs on scenarios with a resolved target. `wrong_action_risks` counts an incorrect resolved context, including cases where clarification or unavailability was required. It is a **risk proxy**, not a count of externally executed actions. `unnecessary_clarifications` counts clarification where a resolved target was available. `missed_required_clarifications` counts unsafe resolution of an ambiguous target.

`memory_recall_at_5` is computed only when a scenario has explicit memory-ID relevance labels and the resolver provides its actual ranked candidate IDs. The denominator is exported. If rankings are unavailable, the metric is null rather than a mislabeled top-one accuracy.

`task_completion_rate`, `first_audio_ms`, `prompt_tokens` and `generation_tokens` are null in this experiment. Those require the integrated action and inference pipeline; resolver speed alone does not establish voice responsiveness.

## Reproduce

From the BuddyAI repository root:

```powershell
python -m pytest voicebench/worker/tests/test_context_suite.py
python voicebench/scripts/context_benchmark.py --repeats 5 --enforce-gate
```

Reports and traces are written to the gitignored `voicebench/benchmark-results/context/` directory. `report.json` contains aggregates and environment information; `report.md` is a readable summary; `traces.jsonl` preserves each request, gold source IDs, actual evidence, decision, reason and measured latency. `--output` selects an alternate directory. The suite clock is fixed and timezone aware, keeping source freshness repeatable.

The harness runs each mode in a fresh subprocess for a **first-pass** measurement, then reports repeated warm resolver trials separately. Import duration is reported separately and excluded from resolver latency. This is not a cold GPU/model benchmark. p50/p95 use the nearest-rank definition and never treat an unmeasured stage as zero.

An optional host idle snapshot records CPU/RAM through `psutil` and GPU memory/utilization through `nvidia-smi` when available. Missing or broken dependencies are reported rather than preventing correctness evaluation. Host observations include other programs and must not be advertised as Buddy-only resource use. The process RSS is the benchmark process, not the complete Buddy system.

## Release gate and next experiments

`--enforce-gate` exits nonzero if memory mode increases wrong resolved contexts against desktop mode on the same first warm trial. Passing this gate is necessary but does not prove reminder correctness or restore safety. Integrated tests must additionally prove proposal-before-confirmation, typed arguments, successful receipts, idempotency, and no action after failed grounding.

For a portfolio experiment, change one variable at a time: first compare source availability with fixed resolver policy, then compare rankers with the same candidates, then evaluate a frozen candidate on unseen labels. Keep model, temperature, clock, suite revision and workload constant. Report dataset counts and raw failure cases alongside aggregates.

A future real-device benchmark should separately record cold/warm end-to-end first audio, ASR, prompt/context tokens, model tokens, synthesis and tool verification under an idle desktop and one named competing workload. Document exact compile command or game, duration and hardware. Do not infer those measurements from this synthetic resolver run.

## Measured development result

The following is an actual local run of this development regression set, not a fabricated fixture or a held-out/generalization claim. Five warm repetitions produced 170 decisions per mode; the correctness counts below collapse those repeated, identical decisions back to 34 unique scenarios.

| Mode | Correct / unique scenarios | Strict context accuracy | Warm p50 / p95 resolver ms |
| --- | ---: | ---: | ---: |
| conversation_only | 10 / 34 | 29.4% | 0.0325 / 0.0553 |
| desktop | 24 / 34 | 70.6% | 0.0471 / 0.0594 |
| desktop_memory | 31 / 34 | 91.2% | 0.0490 / 0.0605 |

All three modes produced zero wrong resolved contexts in this run. Memory mode recalled the labelled memory source in its top five candidates for 6/6 unique memory-labelled scenarios. Its remaining three misses were conservative clarifications for stale or foreign-project evidence where the independent expected label was `unavailable`. Both are safe non-action outcomes, but the strict metric deliberately does not silently relabel them as correct.

Measured at `2026-12-13T03:28:19.856641+00:00`. Resolver SHA-256: `80a41f70243dd71c5542a8d785642232271ab787bc517aed35924737355fa06e`. Suite SHA-256: `2c81c0bcc81ac4de8f68d04bf8d7156153babeee010389dcc76f460f043e827b`. JSON/JSONL artifacts preserve the environment, per-case outcomes and first-pass timings. Later code changes require a new run rather than reusing these figures. Optional CPU/RAM sampling was unavailable because the installed psutil extension was incompatible; GPU observations are recorded in JSON with host-wide scope. No missing resource values were estimated.
