# BuddyAI

BuddyAI is a free, open-source Windows assistant. Talk or type to a local model, ask about your screen, or give Buddy a task to do on your desktop. There is no BuddyAI subscription. Optional online services may require an account or charge for usage.

[Download Windows setup](https://github.com/pranavsaigandikota/BuddyAI/releases/latest/download/BuddySetup.exe) · [Low-end PC setup](#on-a-low-end-pc) · [Technical guide](TECHNICAL.md)

![Buddy planning a movie night in a chat, running on this PC](docs/buddy-chat.png)

## Get started

**You need:** Windows 10 or 11, an internet connection for setup, and about 8 GB of memory or more. A graphics card is optional.

1. Download and run **BuddySetup.exe**. The installer is not signed yet, so Windows may warn about an unknown publisher. If you trust this project, choose **More info → Run anyway**.
2. Leave **Finish setting up Buddy AI** ticked. A setup window installs Ollama and Python if they are missing, then the voice and coding modules and two small models. This can take several minutes. Ollama settings you chose yourself are kept.
3. Buddy opens when setup is done. Choose a local model. **Tools & MCP → Benchmark PC & recommend** can help you pick one for your hardware.
4. Type a question, use push-to-talk, or say your configured wake phrase.

**If setup fails,** it says why. Fix the problem, such as a lost connection, then open **Buddy AI** again to finish. The details are in `logs\setup.log` inside the install folder, normally `%LOCALAPPDATA%\BuddyAI`.

**To uninstall,** use **Windows Settings → Apps → Buddy AI**. It asks before deleting your chats and settings, or the models Buddy downloaded. Ollama stays, because other programs may use it.

**From source:** extract the [ZIP](https://github.com/pranavsaigandikota/BuddyAI/archive/refs/heads/main.zip) and run **Install-Buddy.bat**, which also lets you choose modules. This has the newest changes, which can be ahead of the released installer.

Windows is the supported desktop release. We have used it on one PC so far, and every build is installed and opened on a clean Windows machine. Please [report problems](https://github.com/pranavsaigandikota/BuddyAI/issues). macOS support is in development.

## On a low-end PC

You can start with text chat on the CPU. Add voice, vision, and other modules as you need them.

| If you want… | Start here |
| --- | --- |
| Fast responses on an older PC | Try **Qwen2.5 0.5B**, about a 0.4 GB download, for chat. With 8 GB of system RAM, Buddy suggests **Qwen2.5 1.5B**, about 1 GB. Both often fail at file tasks, so check their work. **Qwen2.5 3B** does better but is slower without a GPU. |
| A slow PC and a faster one at home | Run Ollama on the faster PC and set `BUDDY_OLLAMA_HOST=http://<its address>:11434` on the slow one. Ollama has no password, so do this only on a network you trust. |
| Voice without a dedicated GPU | Install the **Voice** module. Buddy can use **Whisper base.en** for English transcription on the CPU and **Piper** for spoken replies. In voice chat, speaking can interrupt Buddy. Headphones can help if it hears its own playback. |
| A lighter workload | Leave **Think** off for everyday questions and install only the modules you use. The sidebar shows memory use and has **Pause**. Buddy can reduce its workload under resource pressure. |
| Screen help or desktop control | Screen images need a vision-capable model. If you have one installed, Buddy switches to it for that question and then switches back. Desktop cursor work also needs compatible tools and is more demanding than chat. Use **Computer → Senses** to turn off screen awareness if you mainly want chat. |

## Keep it offline, and check that it is

Turn on **Settings → Offline mode** and Buddy refuses every connection beyond your PC, except to hosts you trust. An administrator can [enforce it](docs/OFFLINE_AND_ADMIN.md) for a managed PC, and a mistake in that file keeps Buddy offline. From a source install, check it yourself in a few seconds:

```powershell
.venv\Scripts\python.exe scripts\verify_offline.py
```

The check tries 17 things, such as web requests, DNS, PowerShell and a model download. It fails if anything that should be refused gets through. Offline mode covers Buddy and the programs it starts, not Ollama itself. The guide lists the [limits](docs/OFFLINE_AND_ADMIN.md#what-this-does-not-cover).

## How well small models do

We gave local models 12 kinds of everyday file task, such as renaming files or finding a setting, and checked the files afterwards:

| Model | Runs on | Tasks passed | Typical time per task |
| --- | --- | ---: | ---: |
| Qwen3 4B | GPU | 79% (19 of 24) | 14 s |
| Qwen2.5 3B | GPU | 46% (22 of 48) | 1 s |
| Qwen2.5 3B | 4 CPU threads, no GPU | 54% (13 of 24) | 10 s |
| Qwen2.5 1.5B | 4 CPU threads, no GPU | 21% (5 of 24) | 5 s |

Small models still make mistakes, so read each approval before you accept it. These runs used one fast desktop PC, so expect slower times on an older one. Adding more agents did not help, so Buddy uses one.

**Longer jobs:** on [LRAB](https://github.com/Mingbird/Mingbird-agent), a public benchmark of 18 long file and coding jobs, Buddy scored **0.943** out of 1 with Qwen3.5 4B on a graphics card. The published scores for other tools are 0.968 for Mingbird, whose authors made the benchmark, then 0.893, 0.718, 0.632 and 0.150. This was one run on our PC, and we did not rerun the other tools.

[Method, raw results and how to run it on your PC](benchmarks/README.md)

## Bigger models without a graphics card

Buddy can test the models you have on real file tasks and pick the best one for your PC. If the model engine stops because the graphics card is full, Buddy moves the model to the processor and tries again.

On our fast desktop with the graphics card unused, **gpt-oss 20B** passed 11 of 16 tasks it had not been tuned on, at about 19 seconds each. It needs about 13 GB of free memory, so it will not fit on an 8 GB PC. We have not tested a real low-end PC yet.

[How self-fitting works, and all results](docs/SELF_FITTING.md)

## What it does

- **Chat and voice.** Ask a question, get help writing or coding, customize the wake phrase and voice, or switch to **Think** for harder questions.
- **Desktop and web tasks.** Say “Use your cursor to open Notepad” to request visible desktop control. Buddy asks for missing details before starting an incomplete cursor request. It can also assign web research to browser agents.
- **Bots and routines.** Create bots with their own instructions and chats. Under **Routines → New routine**, assign scheduled work to a bot. Keep Buddy running so it can dispatch the routine.
- **Files, study, and integrations.** Work with local files, study from supported documents, and add available integrations from **Tools & MCP**. Some integrations require credentials or provider setup.
- **Chat history and file undo.** Right-click a message to edit it or rewind the conversation. **History** restores chat backups and offers undo for recorded file changes. File undo stops if a file has changed since Buddy's action. Deleting a whole folder always asks, even after **Approve all**.
- **Optional extras.** Connect a phone through Tailscale, import a voice clip (needs an NVIDIA graphics card and [extra setup](TECHNICAL.md)), or review a video proposal before rendering. Video requires a separately configured runtime and models.

**Buddy doesn't hear you?** Ask it *“Why can't you hear me?”*, or open **Settings → Microphone**. A bar shows what Buddy hears, you can pick a microphone, and **Find my mic** tries each one while you talk. On Automatic, Buddy leaves a microphone that is completely silent.

Press **Ctrl+Alt+J** to show or hide Buddy, **Ctrl+Alt+M** to mute the microphone, **Ctrl+Alt+Space** for push-to-talk, or **Ctrl+Alt+X** to stop. Ask **“Diagnose yourself”** to check Ollama and the active model's capabilities.

Local chat and voice can run on your PC. Web research and optional cloud models contact external services. Control screen and camera access under **Computer → Senses**.

See the [Technical guide](TECHNICAL.md) for architecture, benchmarks, developer setup, and release checks. Released under the [MIT License](LICENSE).
