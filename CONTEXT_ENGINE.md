# Grounded local actions — implementation checkpoint

The workflow is context → resolve or ask → show a typed proposal → confirm → verify and retain a receipt. This deliberately keeps grounding separate from action execution. Selected text and window contents are data; a TOOL string inside an error cannot execute a command through this workflow.

## Try it

Install `requirements_context.txt`, then run `python buddy_context_service.py` for the GPU-independent loopback API on port 8005. The full Buddy voice app mounts the same routes on port 8001 and adds the Context & proposed actions panel.

1. In the panel, supply project uKnight, source Terminal, and the error text when accessibility capture cannot read your application.
2. Say or type “Remind me about this tomorrow at 9 am.” If you omit the time, Buddy asks for it. Two plausible errors produce a single clarification question.
3. Review evidence, date/time and workspace, then confirm. No reminder exists before confirmation. Retrying confirmation returns the same receipt rather than another reminder.
4. “Show me what I was debugging” retrieves saved project context across restarts. “Restore my workspace” proposes a saved capture. Confirming restoration verifies captured process identity and title; changed or closed tabs/windows are reported as partial or failed rather than invented success.

The desktop collector reads Windows accessibility text locally every two seconds; it ignores Buddy/chat/password windows and keeps recent foreground context in RAM. Nothing is uploaded. Manual context cards expire after five minutes. They are explicitly user-provided descriptions, including camera descriptions. A missing camera is mentioned only when a physical-world request needs it. Raw-camera object labels can ground an object-level request but do not prove detailed visual comprehension.

A saved workspace contains up to four recently observed windows, not a complete browser/editor session export. Accessible browser tabs can be reselected by a unique matching title. Closed apps, moved files, unsaved editor state and inaccessible tabs cannot be recreated reliably and remain explicit limitations. No terminal commands are run to restore a workspace. Separate reminder and restore confirmations report partial multi-step success.

## Memory and timing

SQLite stores source, project, timestamp and immutable memory revisions, plus actions, reminders and workspaces. Only current undeleted records are retrieved, scoped by project. Baseline ranking uses keyword overlap and recency; no trained reranker is claimed. Deletion redacts linked evidence. Notifications are local and require Buddy plus a connected UI; a notification claim is not an acknowledgement by a human.

The source budget is three selected records / 3500 characters, with selected text first. Character counts are labelled as characters, not estimated tokens. Ollama final counters record actual prompt/output tokens, load, prefill and decoding timings; prefix-cache hit remains unknown when the backend does not expose it. keep_alive is model residency, not proof of prefix reuse. Microphone timing starts from the last voiced input chunk and records ASR and first main audio separately from processing cues; typed requests do not get fabricated voice timings.

## Validation and portfolio evidence

`python -m pytest tests test_realtime.py test_speech_pipeline.py test_interrupts.py voicebench/worker/tests -q`

`python voicebench/scripts/context_benchmark.py --repeats 5 --enforce-gate`

The independent 34-case synthetic development suite compares conversation-only, desktop, and desktop+memory. See voicebench/docs/context-evaluation.md for actual measured results, hashes, failures, cold/warm resolver-only timings and limits. It does not measure speech/action completion, game/compile contention, held-out generalization or a lower-spec PC. No resume speedup claims should use missing measurements. The original 30-case tool suite is preserved separately.
