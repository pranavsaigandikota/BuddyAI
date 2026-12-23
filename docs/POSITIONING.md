# Where BuddyAI can win

Checked on 2026-12-23. Competitor facts come from their source code and documentation. We did not install or test their products, so "not found" means we did not find it in those pages.

## What others offer

| Project (version) | Offline control | Agents and learning | Task results on modest hardware |
| --- | --- | --- | --- |
| [Atomic Agent](https://github.com/AtomicBot-ai/atomic-agent) (0.12.0, commit `50b410e`) | [`network.offline`](https://github.com/AtomicBot-ai/atomic-agent/blob/50b410e/src/config/docs/user-defaults.md) refuses connections beyond the PC. A user setting; no administrator-managed policy found. Usage analytics are on by default, with an opt-out. | A planner with workers. After long tasks it writes or edits skills and memories. Changes are linted, scanned, journaled and can be undone. `skill eval` compares runs with and without a skill, but we found no step that requires a measured gain before a learned change goes live. | Publishes [GAIA level 1](https://github.com/AtomicBot-ai/atomic-agent#benchmarks): 52.8% with a 9B model, 69.8% with a 35B model. Its repo includes a 4B to 27B task benchmark. |
| [Open WebUI](https://github.com/open-webui/open-webui) (0.14.3) | [`OFFLINE_MODE`](https://github.com/open-webui/docs/blob/main/docs/reference/env-configuration.mdx) stops updates and downloads. External model APIs and web search keep working. | Subagents, off by default | Not found |
| [Jan](https://github.com/janhq/jan) (0.8.8) | Runs offline; no enforced switch found | Parallel subagents | Not found |
| [LM Studio](https://lmstudio.ai/docs/app/offline) (0.4.32, proprietary) | Core works offline; no enforced switch found | Not checked | Not found |
| [AnythingLLM](https://github.com/Mintplex-Labs/anything-llm) (1.21.0) | Telemetry opt-out | Agents and flows | Not found |
| [Goose](https://github.com/aaif-goose/goose) (1.64.0) | Telemetry opt-in; no enforced switch found | Subagents | Not found |
| [OpenHands](https://github.com/OpenHands/OpenHands) (1.58.0) | Not found | Several agents at once | Not found; its recommended local model needs 24 GB of VRAM |

Atomic Agent is the strongest direct competitor, and it is ahead of BuddyAI on signed releases, Linux and macOS packages, and published agent benchmarks. [Grok Bot](https://grok.com/news/introducing-grok-bot) and [ChatGPT dots](https://openai.com/index/introducing-dots/) are cloud products, so they compete for attention but not for offline or managed use.

## What the research says

- A 4-bit Qwen2.5-3B gained nothing detectable from debate, evaluator or planner workflows over the best single-agent setup at equal cost ([2612.15580](https://arxiv.org/abs/2612.15580)).
- An isolated corrector did help an 8B model on long app tasks, from 5.4% to 8.9% completed ([2604.11465](https://arxiv.org/abs/2604.11465)).
- Half of one winning tuned prompt was a memorised answer key ([2610.12601](https://arxiv.org/abs/2610.12601)). This is why our tuner decides on different kinds of task from the ones it learns on.

## Four selling points

| | For | Why switch | Proof |
| --- | --- | --- | --- |
| **1. Offline you can check** (first release) | IT leads and people with confidential files | An administrator sets it, mistakes fail closed, and one command shows that each channel is refused | `python scripts/verify_offline.py` |
| **2. Success rates for small models** | People with ordinary PCs | They see which small model is worth using: Qwen3 4B passed 79% of our file tasks and Qwen2.5 3B passed 46%. They can run the same test on their own PC | `python benchmarks/run.py --model qwen2.5:3b` |
| **3. Tuning that has to prove itself** | Tinkerers and AI engineers | A new profile needs a significant held-out gain within time and memory limits, cannot touch permissions, and rolls back with one command. In [our run](../benchmarks/README.md#does-tuning-help) it refused a real gain for being too slow | `python scripts/tune_agent.py --model qwen2.5:3b` |
| **4. A setup tested on your PC** | People who want a bigger model than their graphics card can hold | Buddy tests installed models on real tasks, moves off a crowded graphics card, and says when an old test no longer counts. gpt-oss 20B passed [11 of 16 unseen tasks](SELF_FITTING.md#what-we-found) with no graphics card | `python scripts/fit_check.py` |

The fourth is the most distinctive, but it is the least proven: one fast PC, small samples, and a repair tested only against a simulated crash. Tools such as [llmfit](https://github.com/AlexsJones/llmfit) already recommend models by hardware, so the difference is testing on real tasks and repairing while running.

We start with the first because it is finished, takes seconds to demonstrate, and matters to buyers who cannot use cloud assistants.

## Before a wide release

In order of risk:

1. **Sign the installer.** Windows warns about unsigned installers.
2. **Test install, update, failed install and uninstall on clean PCs,** including one with 8 GB of memory and no GPU. So far we have only installed from source into a fresh folder on a PC that already had Ollama.
3. **Add update rollback.** Today, people must export their data and keep the old installer.
4. **Make switched-off features stay off.** The feature switches save a preference but do not disable the code yet.
5. **Get an independent security review** of offline mode and approvals before selling to companies.
6. **Measure browser agents, voice, screen and phone features.** None of our benchmark numbers cover them.
