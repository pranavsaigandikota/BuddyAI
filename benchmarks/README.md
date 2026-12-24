# Benchmarks

These measure how often Buddy finishes everyday file tasks with small local models, how long it takes and how much memory it uses.

## Run it

Install Buddy from source, start Ollama and pull a model. Then:

```powershell
ollama pull qwen2.5:3b
.venv\Scripts\python.exe benchmarks\run.py --model qwen2.5:3b --strategies single
.venv\Scripts\python.exe benchmarks\run.py --model qwen2.5:3b --strategies single --cpu-threads 4
```

The first run takes about a minute on a GPU. The second leaves the GPU out and uses four CPU threads. It adds a small `buddy-cpu4-...` model entry to Ollama, which you can remove with `ollama rm`. Add `--out result.json` to save every answer and tool call.

## Versions of the tasks

Version 2 has 20 kinds of task. The 12 from version 1 are all for practice ("train"), because we have studied them. Eight new ones ("heldout") decide whether something really improved.

The code now contains **version 3**. It has the same 20 tasks, but adding a line and copying a file moved to practice after we fixed Buddy's failures on them. That leaves six held out. Scores from different versions cannot be compared.

[Self-fitting](../docs/SELF_FITTING.md#what-we-found) uses version 2. Everything below was measured with version 1.

## Results (version 1)

Single agent, measured on 2026-12-23. All models use Ollama's default 4-bit version and a 4,096-token context.

| Model | Runs on | Tasks passed | 95% interval | Median time per task |
| --- | --- | ---: | ---: | ---: |
| Qwen3 4B | GPU | **19/24** (79%) | 60–91% | 13.6 s |
| Qwen2.5 3B | GPU | 22/48 (46%) | 33–60% | 0.9 s |
| Qwen2.5 1.5B | GPU | 14/48 (29%) | 18–43% | 0.8 s |
| Qwen2.5 3B | 4 CPU threads | 13/24 (54%) | 35–72% | 10.3 s |
| Qwen2.5 1.5B | 4 CPU threads | 5/24 (21%) | 9–40% | 5.1 s |

Qwen2.5 0.5B passed 1 of 12 in one quick run before our fixes, so we suggest it for chat only.

**The model matters more than the number of agents.** Qwen3 4B thinks before it acts, which makes it much slower and much more reliable. No model found a code hidden in one of 30 memos: they searched file names, not contents. Buddy could help here by searching contents when no name matches. We left that alone, because fixing a held-out task and then scoring on it would prove nothing.

### Memory

On four CPU threads, Ollama and the benchmark used at most 1.6 GB with Qwen2.5 1.5B and 2.7 GB with 3B.

Ollama also keeps old prompts in memory, up to 8 GB. After 24 long prompts with Qwen3 4B it used 5.2 GB. With a 512 MB limit it used 1.3 GB. Buddy now limits this cache to 1/16 of the PC's memory when it starts or sets up Ollama. The results above were measured without the limit.

## Do more agents help?

| Model (GPU) | Setup | Tasks passed | Median time | Compared with single |
| --- | --- | ---: | ---: | --- |
| Qwen2.5 3B | single | 22/48 | 0.9 s | |
| | recheck | 27/48 | 2.5 s | 8 better, 3 worse, p = 0.11 |
| | team | 22/48 | 3.1 s | 7 better, 7 worse, p = 0.60 |
| Qwen2.5 1.5B | single | 14/48 | 0.8 s | |
| | recheck | 12/48 | 1.6 s | 4 better, 6 worse, p = 0.83 |
| | team | 14/48 | 2.1 s | 6 better, 6 worse, p = 0.61 |

The team never beat a single agent, and took two to four times as long. So **a single agent is the default**. Rechecking seems to help 3B, as the tuning run below also found, but not 1.5B.

## Did our own fixes help?

Reading the failures turned up faults in Buddy, not only in the models. For example, "move `billing.log` to `archive`" made a file called `archive`. We fixed those and compared the old and new code on seeds nobody had looked at:

| Model | Before | After | Better / worse | p |
| --- | ---: | ---: | ---: | ---: |
| Qwen2.5 3B | 15/48 | 22/48 | 11 / 4 | 0.06 |
| Qwen2.5 1.5B | 8/48 | 10/48 | 3 / 1 | 0.31 |

The direction is good, but neither result is conclusive. We had also seen some failures on held-out tasks before making the fixes. The guard against deleting whole folders was tightened once more after this run.

## Does tuning help?

We ran `scripts/tune_agent.py --model qwen2.5:3b --dry-run`, which tries five other settings on the train tasks and sends the best one to the held-out tasks:

| | Train | Held-out | Median time (held-out) |
| --- | ---: | ---: | ---: |
| Current settings | 7/12 | 12/36 | 0.8 s |
| Recheck | 11/12 | 17/36 | 2.5 s |

The gain held up (5 better, 0 worse, p = 0.03), but the tuner **refused** it for taking 2.5 times as long. Its limit is 1.5 times. If you would rather wait for better results, raise the limit with `--max-slowdown 3` and leave out `--dry-run`. `--rollback` returns to the previous settings.

## Long jobs: LRAB

`lrab.py` runs Buddy on [LRAB](https://github.com/Mingbird/Mingbird-agent), a public benchmark of long file and coding jobs written by the authors of another agent, Mingbird. It uses their scorer without its AI judge, their time limits and their stop-and-resume test. A guard keeps the agent inside the task folder and off the network.

**Buddy scored 0.943 on the 18 held-out tasks** with `qwen3.5:4b` on 2026-12-23. Fifteen tasks scored 1.000. The rest were HWF-09 (0.857), HLH-01 (0.839) and HWF-15 (0.286), where the model got stuck on the "°" sign in a data file and stopped with four files missing.

| Tool | Score |
| --- | ---: |
| Mingbird | 0.968 |
| **Buddy** | **0.943** |
| pi | 0.893 |
| goose | 0.718 |
| OpenCode | 0.632 |
| mini-swe-agent | 0.150 |

The other scores are the ones Mingbird's authors published for their largest model, 4.7B. We did not rerun those tools, and our PC and setup differ, so treat small gaps as ties.

This is one run. An earlier run was stopped after six tasks (five at 1.000, HWF-03 at 0.786) because it showed Buddy mistaking dropped connections for engine crashes. We fixed that and started all 18 again. Runs before that were interrupted or could not start. HWF-15 was restarted once because other programs needed the graphics card. We changed nothing in response to the final scores. [Raw results](results/lrab-heldout-qwen3.5-4b.json)

## How it works

- `run.py` drives the agent loop the app uses, `WorkspaceWindow._stream_once`, with its real file tools. Offline mode is on, there is no shell, and every path must stay inside a temporary folder.
- Version 1 had 12 kinds of task. Names, numbers and positions change with the seed. Checkers look at the files and the answer, never at what the model says it did.
- In version 1, six kinds were for tuning ("train"). The other six decided whether a change is kept ("heldout").
- Every action is approved automatically, so mistakes a person would stop still count.
- `single` answers once. `recheck` has the same agent check its work. `team` adds a reviewer that starts fresh and can only read, and its findings go back for one fix.
- Strategies take turns within each task. Intervals are 95% Wilson intervals, and p comes from an exact one-sided sign test on matching runs.

## Limits

- **One PC:** Windows 11, Core i9-14900KF, 64 GB of memory, RTX 4070 Ti SUPER, Ollama 0.40.25. "4 CPU threads" is this fast processor held to four threads. A real low-end laptop will be slower, and we have not tested one.
- Other programs used the GPU during some runs, which stretched the slowest times. Compare medians.
- Memory is Ollama plus the benchmark process, without Windows, the Buddy window, voice or screen features.
- The samples are small and the tasks are short, in English and about text files. They say nothing about coding, browsing, voice or screen control.

The raw results are in [results/](results/).
