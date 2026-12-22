# BuddyAI Evaluation Report

These are small deterministic fixtures. Speech and wake metrics compare supplied text, screen QA uses supplied cases, and agent checks exercise local functions. They do not measure live ASR, screen perception, or real-world agent performance. Energy values are estimates.

Generated: `2026-12-22 14:25:07`

| Metric | Result |
| --- | --- |
| Word Error Rate (WER) | 0.0571 (5 cases) |
| Wake-word false-accept rate | 0.0000 (0/10) |
| Wake-word true-accept rate | 1.0000 |
| Screen-question accuracy | 1.0000 (3/3) |
| Agent task success rate | 1.0000 (4/4) |

## Per-Query Agent Telemetry

| Task | Model | Tools | Outcome | Latency (ms) | Energy (Wh) |
| --- | --- | --- | --- | ---: | ---: |
| write_and_undo | in_code_tool | write_file, undo | success | 4.48 | 0.000010 |
| durable_receipt_dedupe | in_code_tool | receipt_store | success | 2.59 | 0.000006 |
| camel_injection_block | in_code_tool | delete_path | success | 0.36 | 0.000001 |
| list_folder_readonly | in_code_tool | list_folder | success | 0.33 | 0.000001 |
