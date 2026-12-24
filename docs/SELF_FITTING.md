# Self-fitting: Buddy tests what works on your PC

Tools that recommend a local model usually estimate from its size, or measure tokens per second. Neither tells you whether the model finishes your work on your PC. Buddy checks that directly, in four steps:

1. **Fit.** Try each installed model with and without the graphics card. Leave out setups that cannot fit in free memory, and say why.
2. **Prove.** Give each setup the same real file tasks, using the agent the app uses, and check the files afterwards.
3. **Repair.** If the engine stops, or crawls because the graphics card is crowded, move the model off the card and send the same request again.
4. **Re-prove.** Remember exactly what was tested. If the model, Ollama, graphics driver or hardware changes, the health check says the result no longer counts.

## Try it

From a source install, with Ollama running:

```powershell
.venv\Scripts\python.exe scripts\fit_check.py --models gpt-oss:20b,qwen2.5:3b
```

It uses temporary files in offline mode. Allow several minutes per model. `--apply` makes Buddy use the winner for chat, including its placement and thinking level. `--undo` goes back.

The winner is the setup that passed the most tasks within your time limit (`--max-seconds`, 30 by default). A faster setup is preferred only when it scores within five points and is not measurably worse.

## What we found

Measured on 2026-12-23 without the graphics card. The practice tasks are ones we improved Buddy on. The unseen tasks are eight other kinds, run twice each, and are the fairer score.

| Model | Memory | Unseen tasks passed | 95% interval | Typical time (6 threads) | Practice tasks passed (8 threads) |
| --- | ---: | ---: | ---: | ---: | ---: |
| **gpt-oss 20B, low thinking** | 12.9 GB | **11 of 16** | 44–86% | 19 s | 12 of 12 |
| Qwen2.5-VL 3B | not recorded | 9 of 16 | 33–77% | 4 s | 8 of 12 |
| Llama 3.1 8B | 4.7 GB | 7 of 16 | 23–67% | 11 s | 6 of 12 |

**A 20B model is usable on a processor, but it is not reliable.** Buddy picked it because it passed the most tasks within the 45 seconds we allowed. With this few runs the intervals overlap, so the order of the three models is not certain.

**Practice scores flatter.** The 20B model passed every practice task, then missed about a third of the unseen ones. We stopped an earlier unseen run after five tasks (three passed), then started again with fresh files. Between the two we changed no code, only the thread count, from eight to six.

**Mistakes can lose text.** Asked to add one line to a to-do list, all three models failed both times. The 3B and 8B models replaced the whole list with the new line. We then gave Buddy separate actions for adding lines and copying files, and it now refuses the first attempt to replace a file with much less text. With those, the 3B and 8B models passed both jobs in 20 of 20 tries, up from 0 of 8. Since we fixed these two jobs directly, they now count as practice tasks, and six unseen kinds remain. Still read each approval. Recorded changes can be undone from **History**.

**Low thinking was enough.** On the practice tasks the 20B model passed 12 of 12 at low thinking (13 s each) and 11 of 12 at the normal level (21 s).

Raw results: [unseen](../benchmarks/results/fit-heldout-cpu6.json), [practice](../benchmarks/results/fit-practice-cpu8.json).

**Tokens per second can mislead.** With 3.6 GB of graphics memory free, an 8B model wrote about 8 tokens a second using the card and 13 without it. But the card read a long prompt much sooner: the first word came after 8 seconds instead of 23. Agents read a lot, so the better setup depends on the work.

**A crowded graphics card can be worse than none.** With about 1.5 GB free, Ollama's automatic choice crashed the engine in both of our attempts with the 8B model. With the card left alone, the same model ran at 13 tokens a second.

## How repair works

- Buddy reacts only to signs that the engine itself failed, such as a dropped connection or running out of memory. A malformed request is not blamed on the engine.
- A dropped connection is not always a crash. Ollama sometimes reuses a connection its engine has just closed, and that one request fails at once. Buddy asks again and looks at how long the model took to load: 0.01 seconds means it never left memory, and after a real crash it took 4 to 5 seconds. Only real crashes count towards moving the model. An earlier version got this wrong and slowed a 4B model from 110 to 15 tokens a second for ten minutes at a time.
- If the card has room, it retries normally first. If the model has already answered from the card, it also retries normally first. It moves the model on a second crash within three minutes, or at once when the card is full and the model has not answered yet. It does not move a model that would not fit in free memory.
- If a reply already started, Buddy reports the error instead of repeating it.
- If a spilled-over model writes fewer than 5 tokens a second, Buddy tries it without the card and keeps the change only if it is at least 20% faster.
- After ten minutes it goes back to normal if the card has room.
- Every repair is recorded. Ask **"Diagnose yourself"** to hear about it.

## Limits

- One PC so far: Core i9-14900KF, 64 GB of memory, RTX 4070 Ti SUPER. "No graphics card" means six or eight threads of this fast processor. We have not tested a real low-end PC.
- The repair is tested against a simulated engine that crashes. We have seen real crashes, but not yet with the repair switched on.
- A 20B model needs about 13 GB of free memory. It will not fit on an 8 GB PC and is tight on 16 GB.
- The tasks are short, in English, and about files.
- Buddy moves whole models on or off the card. It does not change quantization or tune individual layers.
