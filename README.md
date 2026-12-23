# BuddyAI

BuddyAI is a free, open-source Windows assistant. Talk or type to a local model, ask about your screen, or give Buddy a task to do on your desktop. There is no BuddyAI subscription. Optional online services may require an account or charge for usage.

[Download Windows setup](https://github.com/pranavsaigandikota/BuddyAI/releases/latest/download/BuddySetup.exe) · [Low-end PC setup](#on-a-low-end-pc) · [Technical guide](TECHNICAL.md)

## Get started

1. Download and run **BuddySetup.exe**. Initial setup needs internet access to download dependencies and models. The installer is unsigned and still awaiting clean-PC validation.
2. Open Buddy and choose a local model. **Tools & MCP → Benchmark PC & recommend** can help you pick one for your hardware.
3. Type a question, use push-to-talk, or say your configured wake phrase.

From a source ZIP, extract the folder and run **Install-Buddy.bat**. Windows is the supported desktop release. macOS support is in development.

## On a low-end PC

You can start with text chat on the CPU. Add voice, vision, and other modules as you need them.

| If you want… | Start here |
| --- | --- |
| Fast responses on an older PC | Try **Qwen2.5 0.5B**, about a 0.4 GB model download. With 8 GB of system RAM, **Qwen2.5 1.5B** is Buddy's CPU recommendation and downloads about 1 GB. These are model sizes. Windows and the running app need additional memory. |
| Voice without a dedicated GPU | Install the **Voice** module. Buddy can use **Whisper base.en** for English transcription on the CPU and **Piper** for spoken replies. In voice chat, speaking can interrupt Buddy. Headphones can help if it hears its own playback. |
| A lighter workload | Leave **Think** off for everyday questions and install only the modules you use. The sidebar shows memory use and has **Pause**. Buddy can reduce its workload under resource pressure. |
| Screen help or desktop control | Screen images need a vision-capable model. Desktop cursor work also needs compatible tools and is more demanding than chat. Use **Computer → Senses** to turn off screen awareness if you mainly want chat. |

## What it does

- **Chat and voice.** Ask a question, get help writing or coding, customize the wake phrase and voice, or switch to **Think** for harder questions.
- **Desktop and web tasks.** Say “Use your cursor to open Notepad” to request visible desktop control. Buddy asks for missing details before starting an incomplete cursor request. It can also assign web research to browser agents.
- **Bots and routines.** Create bots with their own instructions and chats. Under **Routines → New routine**, assign scheduled work to a bot. Keep Buddy running so it can dispatch the routine.
- **Files, study, and integrations.** Work with local files, study from supported documents, and add available integrations from **Tools & MCP**. Some integrations require credentials or provider setup.
- **Chat history and file undo.** Right-click a message to edit it or rewind the conversation. **History** restores chat backups and offers undo for recorded file changes. File undo stops if a file has changed since Buddy's action.
- **Optional extras.** Connect a phone through Tailscale, import a voice clip for supported NVIDIA hardware, or review a video proposal before rendering. Video requires a separately configured runtime and models.

Press **Ctrl+Alt+J** to show or hide Buddy, **Ctrl+Alt+M** to mute the microphone, **Ctrl+Alt+Space** for push-to-talk, or **Ctrl+Alt+X** to stop. Ask **“Diagnose yourself”** to check Ollama and the active model's capabilities.

Local chat and voice can run on your PC. Web research and optional cloud models contact external services. Control screen and camera access under **Computer → Senses**.

See the [Technical guide](TECHNICAL.md) for architecture, benchmarks, developer setup, and release checks. Released under the [MIT License](LICENSE).
