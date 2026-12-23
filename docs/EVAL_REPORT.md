# BuddyAI function checks

These run fixed inputs through local functions. No model is involved, so they do not measure speech recognition, screen understanding or task success. For measured results, see [benchmarks](../benchmarks/README.md).

Generated: `2026-12-23 12:25:52`

| Check | Result |
| --- | --- |
| WER formula on supplied text pairs | 0.0571 (5 cases) |
| Wake-phrase text matcher, false accepts | 0.0000 (0/10) |
| Wake-phrase text matcher, true accepts | 1.0000 |
| Tool, undo and injection checks | 1.0000 (4/4) |

## Tool checks

| Check | Tools | Outcome | Time (ms) |
| --- | --- | --- | ---: |
| write_and_undo | write_file, undo | success | 25.59 |
| durable_receipt_dedupe | receipt_store | success | 6.78 |
| camel_injection_block | delete_path | success | 0.97 |
| list_folder_readonly | list_folder | success | 0.90 |
