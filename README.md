# BuddyAI

**BuddyAI is a free, open-source AI assistant for Windows.** Ask it to explain what’s on your screen, research a question, organize notes for studying, or help with files. Talk to it or type. Everyday AI features can run on your PC with Ollama and require no BuddyAI subscription. Optional online providers may require an account or charge for usage.

[Download Windows setup](https://github.com/pranavsaigandikota/BuddyAI/releases/latest/download/BuddySetup.exe) · [Get started](#run-locally) · [What it does](#what-it-does) · [Privacy and control](#privacy-and-control) · [Architecture](#architecture) · [Performance](#performance) · [Validation](#validation)

## Try it with a real task

- **Understand your screen.** “Explain this error in plain English and tell me what to try first.”
- **Get help researching.** “Compare three options and give me the tradeoffs.” Browser agents can split the research and combine findings.
- **Study from your notes.** Turn supported documents into study notes and quizzes.
- **Make it yours.** Set your wake phrase, keyboard shortcuts, and speaking voice. Compatible NVIDIA systems can import a reference clip locally for voice cloning.
- **Create a video.** Ask for a short clip, review Buddy’s idea and suggest edits, then approve a render if it matches what you want.

## Privacy and control

Local models handle chat, speech, and screen analysis on supported hardware. Browser research contacts websites. Phone access and optional cloud models need separate setup. Workspace file changes, shell commands, and connected MCP tools require approval. Verified Workspace file edits can be undone when the document has stayed unchanged since the edit. Capture exclusion is a setting for supported windows and recording software.

## Engineering updates

- **Setup modes, privacy policy & data portability (`modes.py`, `data_portability.py`, `docs/PRIVACY_POLICY.md`, `docs/LEGAL_AND_CLAIMS.md`)**: First-run wizard asks *"How will you use this?"* with four presets — **Open** (default, free & unrestricted), **Custom**, **Developer** (localhost OpenAI-compatible API in `dev_api.py` with Bearer token and secret redaction), and **Regulated** (admin-locked offline mode, isolated workspace, non-Chinese model allowlist, evidence-linked fields, and hash-chained audit trail with standalone offline verifier `scripts/verify_audit.py`). Zero sign-up or telemetry; **Export / Import my data (`.zip`)** moves chats, memories, routines, settings, and skills between PCs with SHA-256 verification.
- **Adaptive auto-runtime & self-healing (`auto_runtime.py`, `hw_setup.py`, `ollama_client.py`)**: Benchmarks GPU/VRAM/RAM/CPU/disk at setup, defaults to universal `qwen2.5:0.5b`, recommends the fastest model that fits in VRAM (e.g., `qwen2.5:3b` at `num_ctx=4096` on 4 GB GPUs), keeps `nomic-embed-text` resident alongside the chat model (`max_loaded_models=2` on `>= 3.5 GB` VRAM), matches typed and voice `num_ctx` to prevent reloads, auto-starts Ollama with tuned flags, gracefully handles HTTP 400/404/429/5xx/timeouts (including Ollama `< 0.5.0` schema fallback), and provides a single managed models folder with one-click delete in **Tools & MCP**.
- **Chatbox `Think` toggle & `JARVIS_NO_SWAP` (`workspace_ui.py`, `pc_tools.py`)**: Checkable **Think** pill in the chat composer escalates to larger reasoning models on demand while normal chat stays fast on the resident model. Set `JARVIS_NO_SWAP=1` to keep the resident model for coding/reasoning requests while preserving Think/Deep research.
- **Multi-model orchestrator & opt-in LEDGER (`orchestrator/`, `scripts/benchmark_orchestrator.py`, `scripts/benchmark_ledger.py`)**: Modular `asyncio` orchestrator package (Constrained Utility Router with warm-effort escalation, Tiered Memory & Value-Density Eviction Controller with `T_dwell`/`T_cd`, Single-Flight Loader, sliding-window Circuit Breakers, Aging Priority Queue, Dual-Ascent Telemetry Updater, and Ollama/OpenAI/vLLM/Mock adapters) plus opt-in SQLite-WAL **LEDGER** staged verification (`JARVIS_LEDGER=1` / toggle in **Tools & MCP**, off by default so voice chat stays fast).
- **Branded launcher, installer & clean uninstaller (`installer/BuddyLauncher.cs`, `installer/BuddySetup.iss`, `scripts/build_release.ps1`, `scripts/uninstall_buddy.ps1`, `.github/workflows/build-installer.yml`)**: Builds a windowless `BuddyAI.exe` launcher with the `assets/buddy.ico` logo, shareable `Buddy-Windows.zip`, CI-built `BuddySetup.exe`, and clean uninstaller that removes `.venv`, `logs`, and caches (with optional prompts for user data and downloaded models).
- **Geometric creature icons with mouse-tracking dot eyes & color mixes (`mascot.py`, `workspace_ui.py`)**: 9 geometric polygon/circle creature families with 2 circular dot eyes that follow the cursor, plus curated and custom 3-tone color mixes in the inspector.

- **Unified safety gate, file undo & durable receipts (`safety_gate.py`)**: Workspace and selected JARVIS paths use a shared gate, SQLite receipts, and run records. Workspace file undo checks post-action state before restoring. Full browser coverage and crash-safe replay remain release blockers.
- **Workspace approvals (`pc_tools.py`)**: Registered read-only tools can run without prompting. File mutations, PowerShell, and MCP calls require explicit approval.
- **Provenance checks inspired by CaMeL (`safety_gate.py`)**: Web, file, and MCP outputs are tagged as untrusted provenance so external content can inform a task but can never authorize an action.
- **Latency tail diagnostics & small-model-first routing (`ollama_client.py`, `trace_logger.py`)**: Tracks TTFT, `model_reload` (`load_duration`), `prompt_cache_miss`, and per-query energy (Wh) in `data/traces.db`, with automatic fallback from small fast models to larger models.
- **Hardware tiers, setup benchmark & evaluation suite (`hw_setup.py`, `eval_suite.py`)**: `Lite`, `Standard`, and `Full` hardware tiers with an install-time throughput benchmark plus deterministic fixtures for WER calculation, wake-phrase matching, screen QA, and tool behavior ([EVAL_REPORT.md](docs/EVAL_REPORT.md)).
- **`agentskills.io` Markdown skills & security scanner (`skills.py`, `skill_gallery.py`)**: Taught workflows save as human-readable `data/skills/<slug>/SKILL.md` files and pass a pre-load security scanner before execution.
- **FTS5 session search & `USER.md` / `MEMORY.md` (`memory_engine.py`)**: Adds SQLite FTS5 full-text search across past sessions alongside vector embeddings and layered Markdown profiles.
- **Hardened phone control, Tailscale ACLs & opt-in Telegram (`phone_chat.py`, `telegram_gateway.py`)**: Per-device revocable tokens, sliding-window rate limits, phone approve/deny prompts, voice memo uploads, VPN-scoped remote power dry runs with audit logging, [tailscale-acl-template.json](docs/tailscale-acl-template.json), and user-ID-whitelisted Telegram support.
- **Windows auto-start, LAN Wake-on-LAN helper & remote desktop (`scripts/autostart_windows.ps1`, `wake_helper/`, `docs/REMOTE_DESKTOP.md`)**: Tray logon task with `--lazy-models`, Dockerized LAN WoL helper, and Sunshine/Moonlight + RustDesk setup guide.
- **Cross-platform shims, open-source docs & demo skits (`platform_utils.py`, `CONTRIBUTING.md`, `demo_skit.py`)**: Windows/macOS/Linux helpers, contributor guide, issue templates, and screen-aware demo skit generator.
- **Toggleable screen-recorder invisibility (`platform_utils.py`, `core.py`, `main.py`, `workspace_ui.py`)**: Request capture exclusion for supported BuddyAI windows (`WDA_EXCLUDEFROMCAPTURE` on Windows / `NSWindowSharingNone` on macOS) via the tray menu, **Assistant settings → Hide BuddyAI from screen recorders & screenshots**, or `Ctrl+Alt+H`.
- **Customizable keyboard shortcuts (`shortcuts.py`, `main.py`, `workspace_ui.py`)**: Toggleable global hotkeys (`Ctrl+Alt+J` panel, `Ctrl+Alt+M` mic, `Ctrl+Alt+Space` push-to-talk, `Ctrl+Alt+X` stop, `Ctrl+Alt+H` screen-recorder hide, `Ctrl+Alt+K` quick ask) configurable in **Assistant settings**. Saved combinations take effect on restart.
- **Anti-slop website & iterative production-backend pipeline (`web_builder.py`, `pc_tools.py`, `data/skills/web-*`)**: Automatically infers full-stack needs (user accounts, PBKDF2/bcrypt auth, SQLite/Pydantic layered architecture) from plain-English requests, scores UIs with `audit_website` (24-point anti-slop check), runs static backend checks with `verify_backend`, and tracks mid-run comments until an iteration acknowledges their IDs. These checks are advisory and do not establish working authentication or production readiness.
- **Modular, toggleable install & features (`features.py`, `requirements-core.txt`, `scripts/install_buddy.ps1`)**: First-time setup asks which optional modules (`voice`, `coding`, `study`, `browser`, `phone`, `media`) you want and adds their dependencies to the core install. **Assistant settings** stores preferences. Re-run setup to install missing dependencies. Runtime module disabling is still pending.

## Assistant settings

Open **Settings** from the Workspace sidebar to choose a wake word or phrase, change Buddy’s creature color mix, or set reply length. Balanced replies are short for everyday queries and allow complete code and detailed explanations. Select a speaking voice or drop a clear 3–12 second clip to import a voice locally. Import requires FFmpeg, local speech recognition, and a supported NVIDIA GPU running F5-TTS. Use clips with the speaker’s permission. Buddy saves imported reference audio and its transcript under `data/voice_clips/`.

## What it does

| Capability | What you can do | Implementation |
| --- | --- | --- |
| Voice and desktop UI | Say **“Hey Jarvis”**, use push-to-talk, or type in the tray panel. Hear replies while they are being generated and interrupt them when needed. | PyQt6, sounddevice, Silero VAD, faster-whisper/CTranslate2, Resemblyzer speaker verification, F5-TTS, Windows SAPI fallback. |
| Screen and camera | Ask about a visible error or UI, read the active window, or ask what the webcam sees. The webcam opens only for that request and is released right after the frame is captured. | MSS, perceptual hashing, OpenCV, foreground-window tracking, and Qwen3-VL via Ollama. |
| Conversation and memory | Continue a discussion, recall prior work and preferences, update remembered facts, or reset the current conversation. | Recent turns and compressed session notes plus SQLite facts and episodes, Nomic embeddings, cosine retrieval, and deduplication and supersession. |
| Tools and desktop control | Inspect the screen, list processes and windows, read or edit permitted files, operate supported app controls, and manage lighting. | 17 registered function schemas, explicit-action checks, Win32, UI Automation, and a visible desktop cursor. |
| Workspace approvals | Workspace file changes, terminal commands, and MCP calls require a fresh confirmation. Autopilot is paused while folder permissions and undo are being built. | `pc_tools.run` applies the gate before dispatch. Study tools use the same entry point. |
| One-click MCP tools | Add Files, Browser, Memory, Web fetch, Time, Step-by-step thinking, Git, or GitHub from Tools & MCP with one **Add** button. If Node.js or uv is missing, Buddy offers to install it. | `mcp_catalog.py` installs the runtime with winget or Homebrew. MCP servers trust the OS certificate store, so first-run downloads work behind antivirus HTTPS scanning. Server errors appear in plain words. |
| Free cloud brain (optional) | On weak PCs, turn on a free cloud model (NVIDIA, OpenRouter, Gemini, or any OpenAI-compatible service) in Tools & MCP for smarter, faster answers. It's off until you add a key. | `cloud_brain.py` converts Ollama's chat format to OpenAI's and back, including tool calls. Requests with screenshots or camera frames never leave the PC. If the cloud fails before the first word, Buddy answers with the local model. |
| Instant commands | Time, date, volume, media keys, brightness, lock, and "open &lt;app or site&gt;" run in under a millisecond with no model call. Bare "stop" still means stop talking. | `instant.py` handles short, exact phrasings only; anything longer goes to the model. Apps come from Start Menu shortcuts and `Get-StartApps`, indexed in the background at startup. |
| Voice on any PC | Speech in and out works without a GPU. | Without an NVIDIA GPU with 8 GB+ VRAM, Buddy uses Whisper `base.en` on the CPU (5 s of speech transcribes in about 0.4 s on 2 threads) and the Piper voice (60 MB, downloaded once; faster than real time on the CPU). The installer uses CPU PyTorch and skips F5 when there's no NVIDIA GPU. |
| Live resource monitor & auto-downshift | Sidebar shows live VRAM and RAM use with **Pause** and **Stop** (`Ctrl+Alt+X`) buttons. Shrinks to a smaller model or Quiet mode when a game/editor starts, free VRAM drops, the laptop is on battery, or the GPU runs hot—with a 45 s recovery hold and an **Override** button. | `resource_monitor.py` polls every 5 s in a daemon thread; hysteresis prevents flip-flopping; `_stream` respects Pause, Quiet mode (`4096` ctx), and downshift. |
| Weak-PC computer control | On PCs without a usable GPU (< 2 GB VRAM), Buddy uses commands and file APIs first, then UI Automation, with screenshots off by default, one step at a time, and no Autopilot. | `hw_setup.is_weak_pc()`, `pc_tools.WEAK_PC_CONTROL_PROMPT`, and `pc_tools.needs_approval()` lock out Autopilot and require confirmation on delete, send, buy, and settings actions. |
| Browser agent teams | Split a research or comparison request among workers. Watch their independent cursors, share findings across tasks, produce a report, and stop individual jobs. | Async planner and scheduler, Playwright/CDP, per-agent pages or windows, shared findings, dependent writing and review, and load-aware concurrency. |
| Routines and teaching | Schedule recurring checks or briefings and demonstrate a browser workflow for later reuse. | Persistent routine definitions, scheduling and change detection, and event capture compiled into reusable instructions. |
| Original video | Ask for a skit or cinematic clip, review an idea informed by the active screen, revise it, then approve it for rendering. Check progress and retrieve the MP4. | Story and shot planning, Wan 2.2 TI2V via ComfyUI, optional reference images and clips, job files and resumable checkpoints, narration, captions, and FFmpeg assembly. |
| Footage and creative tools | Run character-replacement or motion-transfer workflows with supplied references, generate or convert media through configured tools, and run Blender jobs. | OpenJutsu and Wan animation integrations, segmented generation and stitching, FFmpeg, Blender automation, and optional Noise Studio integration. |
| Phone and home integrations | Send messages and images to the assistant, stream replies to a phone on the tailnet, and access media. Configure Wake-on-LAN helpers or Govee lighting. | FastAPI, WebSockets, token authentication, Tailscale, optional Drive sync-folder copies, LAN magic packets, and Govee LAN or cloud integration. |

Example requests include “Hey Jarvis, explain the error in this window,” “Use agents to compare these three options,” and “Make an 18-second skit based on my screen.” For a new video, **“Approve video”** starts the render after review. Optional model, browser, and service dependencies are described in [Run locally](#run-locally).

## Architecture

```mermaid
flowchart LR
    A[Microphone] --> B[Wake, VAD, STT]
    B --> D[Async turn orchestrator]
    C[Desktop text and phone chat] --> D
    E[Screen and webcam] --> D
    M[(SQLite plus embeddings)] <--> D
    D <--> V[Ollama Qwen3-VL]
    D --> S[Sentence queue and TTS]
    S --> H[Speaker, HUD, and phone feedback]
    D --> T[Tool registry]
    T --> W[Browser worker pool]
    T --> P[Windows UI and local files]
    T --> R[Approved media jobs]
    R --> F[ComfyUI, OpenJutsu, FFmpeg]
```

### Engineering decisions

- **Low-latency audio.** The listener processes 16 kHz audio in 512-sample frames (32 ms). A voice-activity score and a volume floor that adapts to room noise filter short transients. Wake checks can run without changing the tray or light. A verified wake opens the conversation turn, and a wall-clock timeout handles a missing microphone signal. Sentence-level speech queues allow early playback, while cancellation discards stale audio and background announcements wait their turn.
- **Local inference and grounding.** `qwen3-vl:8b-instruct` streams text and function calls from Ollama with a 12,288-token context. Every request uses the same value, because a different context size makes Ollama reload the model. Stable prompt instructions allow prefix caching. The current turn receives relevant screenshots, camera frames, and recalled facts. Conversation history stores text. Long-form replies can continue across generation limits.
- **Two levels of memory.** Recent turns are kept verbatim and older session details are compressed. Durable facts and episodes use local embeddings and NumPy cosine similarity over SQLite records. The memory learner runs in the background, deduplicates repeated facts, and supersedes conflicting entries while retaining history.
- **Task scheduling.** The planner can create up to 12 tasks per plan, including writer and reviewer tasks. The scheduler releases tasks after dependencies resolve, shares intermediate results, and supports cancellation. A global governor limits live browser workers based on RAM, CPU load, and battery state. Model calls have a separate concurrency budget to leave room for interactive requests.
- **Computer interaction.** Browser workers send input to their own Playwright pages and draw independent cursors. The hub can recover from profile contention using a separate profile. On Windows, supported UI Automation actions can act directly on controls. Other desktop clicks and keys use shared system input and wait when the user is active.
- **Media jobs.** Conversational video proposals use the latest request and relevant screen details, then wait for separate approval. Rendering persists job state, generation graphs, prompt IDs, and intermediate files so a worker can resume after an interruption. Reference-driven workflows use distinct backends and require their own model and asset setup.
- **Control boundaries.** File tools constrain write locations and back up edits. Browser and desktop guards cover common purchase, send, and checkout controls. Optional publishing is a separate utility with a SQLite ledger and duplicate checks. These checks are application safeguards. Desktop tools operate with the workstation user’s permissions.

## Performance

**Reference workstation:** Windows, NVIDIA RTX 4070 Ti SUPER with 16 GB VRAM, Python 3.11, PyTorch 2.6, CUDA 12.4, and local Ollama. The table aggregates development logs across multiple sessions on that workstation. Each row reports its own population. Values are descriptive, with no claim about production traffic or other hardware.

| Metric | Samples | Median | p90 | Measurement boundary |
| --- | ---: | ---: | ---: | --- |
| Turn start → first sentence queued for speech | 100 | **614 ms** | **1,647 ms** | Most recent 100 logged first-sentence events. Includes orchestration before the queue event. Excludes audio capture, speech synthesis, and playback. |
| Transcription processing for 3–5 s audio clips | 29 | **371 ms** | **473 ms** | Logged STT events with clip durations between 3 and 5 seconds, including rejected or empty candidates. Excludes capture and endpointing. |
| Speech input initialization | 63 | 2.6 s | 4.2 s | Logged speech input readiness timer, including model warm-up. |
| F5-TTS initialization | 57 | 3.2 s | 6.7 s | Logged F5 initialization timer, including model, reference voice, and warm-up. |
| Ollama warm-up | 58 | 10.7 s | 17.4 s | Logged startup warm-up timer across sessions. |

Median is the usual middle value and p90 uses nearest rank. Initialization timers overlap during startup and should not be added together. Event sampling excludes requests that never reached the relevant log marker. Raw logs are gitignored because they can contain transcripts and other local context.

**Isolated model check.** A separate 12-request run streamed short technical answers through the local Ollama client using `qwen3-vl:8b-instruct`. After one uncounted warm-up, consecutive requests used the same two-sentence instruction, temperature 0, a 64-token output cap, and different prompts about concurrency, databases, networks, embeddings, caches, and testing. Median decode throughput was **93.9 tokens/s** (range **65.8–96.3**), calculated per request from Ollama’s `eval_count / eval_duration`. Time to first non-whitespace streamed content was **36.6 ms median**, **2.95 s p90**, and **12.64 s max**. This check excludes screenshots, tools, microphone input, and TTS. Its long tail makes the logged first-sentence metric above a better resume number for the complete application path up to the speech queue.

**Configured scale and test coverage.** The team scheduler supports **3 simultaneous jobs**, **up to 6 live browser workers across those jobs**, and **12 tasks per plan**. The test suite checks a six-worker plan, unique window tiles, desktop routing, and throttling under load. A live smoke test verified two browser workers could click separate pages without moving the Windows pointer. These are capacity settings and functional checks. They do not measure six-worker throughput or task success rates.

**Media defaults.** The original-video CLI accepts **6–60 seconds** and uses **24 fps** output. Draft defaults are **320 × 576** with **12** diffusion steps. Standard defaults are **480 × 832** with **20** steps. Source-motion and character-replacement workflows have separate profiles. Render time and fidelity vary with the model, footage, and GPU load.

## Run locally

**Simplest source setup on Windows:** get the project from GitHub, extract it, and open `Install-Buddy.bat` from the project folder. Follow the prompts to select modules. This is a development setup. The standalone Windows installer is currently unsigned and has not passed clean-machine release testing.

**Developer setup:** install [Ollama](https://ollama.com/) and [uv](https://docs.astral.sh/uv/) on Windows. The full dependency list targets Python 3.11 and NVIDIA CUDA. Use the Windows setup script and CPU-compatible options for a machine without a supported NVIDIA GPU.

```powershell
uv venv .venv --python 3.11
uv pip install -r requirements.txt --python .venv\Scripts\python.exe --native-tls --index-strategy unsafe-best-match
powershell -ExecutionPolicy Bypass -File scripts\setup_ollama.ps1
.\run_buddy.bat
```

| Control | Shortcut or location |
| --- | --- |
| Show or hide the tray panel | `Ctrl+Alt+J` or click the tray icon |
| Toggle microphone | `Ctrl+Alt+M` |
| Push-to-talk | `Ctrl+Alt+Space` or **Talk** |
| Stop | `Ctrl+Alt+X` or **Stop** |
| Camera, screen access, wake mode, voice, and phone entry point | Tray right-click menu or panel |

- **Browser workers.** Use installed Brave or the Playwright Chromium fallback. Sign in through the agent browser when a job needs an account.
- **Video and Blender.** Video uses a configured ComfyUI runtime, Wan weights, and FFmpeg. Some backend launchers on the development machine share the sibling Noise Studio installation. OpenJutsu and Blender have separate runtime and asset requirements. See [Wan video setup](skills/wan-video/SKILL.md), [OpenJutsu workflow](skills/openjutsu-swap/SKILL.md), and [Blender tooling](studio.py).
- **Phone and power.** Tailscale is optional for desktop use and required for the documented remote phone setup. Cold Wake-on-LAN needs an already-on device on the local network. See [phone setup](docs/PHONE_CHAT.md).
- **Configuration.** See [`config.py`](config.py) for `JARVIS_` overrides, including wake phrase, model, audio devices, voice, ambient sensing, and browser worker cap. [`run_jarvis_debug.bat`](run_jarvis_debug.bat) opens a console. The app keeps settings, local memory, voiceprints, and job artifacts under `data/` and logs under `logs/`.

## Repository map

| Area | Files |
| --- | --- |
| Desktop runtime and orchestration | [`main.py`](main.py), [`brain.py`](brain.py), [`core.py`](core.py), [`config.py`](config.py) |
| Speech, perception, models, and memory | [`audio_io.py`](audio_io.py), [`voiceprint.py`](voiceprint.py), [`perception.py`](perception.py), [`ollama_client.py`](ollama_client.py), [`memory_engine.py`](memory_engine.py) |
| Tools, agent teams, and routines | [`actions_mcp.py`](actions_mcp.py), [`computer_use.py`](computer_use.py), [`swarm.py`](swarm.py), [`routines.py`](routines.py), [`teach.py`](teach.py), [agent workspace](docs/AGENT_WORKSPACE.md) |
| Generation, editing, and export | [`local_video.py`](local_video.py), [`video_references.py`](video_references.py), [`wan_animate.py`](wan_animate.py), [`openjutsu.py`](openjutsu.py), [`studio.py`](studio.py), [`publish.py`](publish.py) |
| Network and hardware integrations | [`phone_chat.py`](phone_chat.py), [`phone_share.py`](phone_share.py), [`wake_lan.py`](wake_lan.py), [`light.py`](light.py) |

### Resource use

The app stays light when idle. Sensors and large models run only while a feature needs them.

| Change | Effect |
| --- | --- |
| Webcam opens on demand | No background capture loop. The camera opens for a single request, reads a few frames so exposure settles, then releases (the webcam LED turns off). |
| Speech and voice models load on first use | Whisper and F5-TTS load when the microphone or spoken replies are turned on, not at every startup. |
| Characters repaint only when they change | Mascots redraw while working, blinking, or following the pointer. They skip frames while idle, and hidden or minimized windows are skipped. |
| Ghost cursor timer stops when hidden | The overlay timer runs only during an agent's on-screen movement. |
| One context length for all requests | Chat, study, and background calls share one `num_ctx`, so Ollama keeps the chat model loaded instead of reloading it between tasks. |

**Measured at idle** (one session on the reference workstation, app running with the chat model loaded):

| Metric | Before | After |
| --- | ---: | ---: |
| Process CPU, one core | about 24% | about 1.7% |
| Private memory | 6,150 MB | 2,350 MB |
| Threads | 140 | 78 |
| GPU memory in use (`nvidia-smi`, chat and embedding models) | about 9,675 MiB | about 10,980 MiB, under the 13,500 MiB guard |

The "before" figures come from the same app before these changes and are a single sample, so treat them as approximate. GPU memory went up because the 12,288-token context reserves more cache than the earlier 8,192 setting, and it still stays under the guard.

**Trade-off:** presence detection (greeting you when you return) and wave check-ins relied on a continuously running camera. They no longer run, so the camera is only used when you ask it to look.

## Validation

The following checks can run independently of a full voice or media session. The phone check uses loopback, and the publishing check fakes external services. The browser guard test requires a Playwright-compatible browser.

```powershell
.venv\Scripts\python.exe -X utf8 -m pytest -q
.venv\Scripts\python.exe -X utf8 scripts\wake_gate_test.py
.venv\Scripts\python.exe -X utf8 scripts\team_workspace_test.py
.venv\Scripts\python.exe -X utf8 scripts\phone_chat_test.py
.venv\Scripts\python.exe -X utf8 scripts\guard_test.py
.venv\Scripts\python.exe -X utf8 scripts\publish_dedupe_test.py
```

The checks cover wake gating and speaker rejection, desktop routing and agent scheduling, phone authentication and message forwarding, guarded browser actions, and idempotent publishing retries. [`scripts/smoke_test.py`](scripts/smoke_test.py) and [`scripts/long_reply_test.py`](scripts/long_reply_test.py) exercise local Ollama with an installed model. Logs record voice, model, and job timings. Word error rate, speaker false-accept rates, visual grounding accuracy, and benchmarked agent task success are open evaluation areas.

## Roadmap (what needs to be added)

### Workspace reliability
- **Workspace chat `(no reply)` after tool calls:** reasoning/thinking models like `gpt-oss:20b` can return empty `message.content`. Workspace now retries once without tools and gives an explicit status if no final reply arrives. Internal reasoning is never displayed.

### Planned features
- **Secret scrubbing for cloud brain:** redact API keys, one-time codes, passwords, and card numbers before any text is sent to a cloud model.
- **Unified approval gate & scoped Autopilot:** route every tool call (including MCP) through one gate; limit Autopilot to reversible actions inside user-approved folders; ensure web content can never authorize actions.
- **File undo & run log:** back up files before edit, move, overwrite, or delete; treat PowerShell as permanent unless known safe; add a run log showing what Buddy did, what it verified, and what can be reversed.
- **Proof of done:** verify file and command results in code after each action.
- **Assistant menu (Name, Voice, Wake phrase):** default name **Buddy** / wake phrase **"Hey Buddy"**; UI to change name, wake phrase, and voice, preview voice, test wake phrase, warn on accidental-trigger phrases, and reset to defaults.
- **Hardware tiers (Lite / Standard / Full) & setup benchmark:** run a quick per-model benchmark at setup (speed + peak memory) instead of guessing from GPU name; Lite tier (2 GB VRAM / 8 GB RAM, `qwen3.5:2b` or `0.8b`, 4096 ctx, thinking off, greyed-out unavailable options with reasons and override).
- **Speed & latency polish:** small model + short context for easy requests with one retry on the bigger model if a check fails; trim/summarize old conversation; send only the tools a task needs.
- **Idle background job queue:** pause background jobs when RAM is nearly full and run queued heavy jobs when the PC is idle.
- **First-launch experience:** show GPU, RAM, and disk needs per tier before download, a plain privacy/safety summary, and one-click starter tasks.
- **UI-Automation Pilot:** drive Windows apps by accessibility button/field names (screenshots only as a last resort), stop on Esc-twice or mouse move, never type passwords or card numbers, and pause after a step budget to ask before continuing.
- **Personal tools:** reminders, morning brief, weather, Google Calendar (secret ICS link), and Gmail read/draft (app password).

### Research notes

- [Cordon](https://arxiv.org/pdf/2606.17573) is relevant to Ghost Run. Stage file changes and external effects separately, then validate the original state before applying an approved change.
- [DeltaBox](https://arxiv.org/html/2605.22781v1) is useful as a checkpointing reference. Its Linux overlay and process checkpoint mechanisms do not directly supply Windows undo.
- [CaMeL](https://arxiv.org/abs/2503.18813) motivates an explicit separation between trusted user authority and content supplied by files or websites. Buddy's current prompt and per-call approval do not implement that architecture.
- [Work2Skill](https://arxiv.org/abs/2610.12984) informs demonstrations that become editable skills. [AppAgent-Claw](https://arxiv.org/html/2606.05171) informs structured actions, replay and verification. [OpenJarvis](https://hazyresearch.stanford.edu/blog/2026-05-15-minions-to-openjarvis-retrospective) is relevant to local execution and collecting useful traces.

### Release checks still open

Remote shutdown, restart, and sleep are dry-run only. An unsigned installer is a development artifact.

- Run the untrusted-page deletion scenario in a disposable VM after the shared gate covers the browser and desktop executors.
- Kill a worker mid-run and verify that durable action receipts prevent duplicate effects after restart. The current Workspace duplicate guard is in memory and only covers one turn.
- Verify installer signing and uninstall on a clean Windows machine, then benchmark the three hardware tiers.

## License

See [LICENSE](LICENSE). Model weights and optional external tools have their own terms.
