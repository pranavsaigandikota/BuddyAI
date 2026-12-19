# BuddyAI · JARVIS

**A local multimodal AI copilot for Windows.** BuddyAI listens for a wake phrase, answers questions about the active screen or webcam, remembers user preferences, and runs browser, desktop, and media workflows. The project combines real-time audio, local model serving, tool execution, and human review in one desktop app. Core inference runs on the workstation. Browser research, remote phone access, and optional service integrations use the network.

[What it does](#what-it-does) · [Architecture](#architecture) · [Performance](#performance) · [Run locally](#run-locally) · [Validation](#validation) · [Resume bullets](#resume-bullets)

## What it does

| Capability | What you can do | Implementation |
| --- | --- | --- |
| Voice and desktop UI | Say **“Hey Jarvis”**, use push-to-talk, or type in the tray panel. Hear replies while they are being generated and interrupt them when needed. | PyQt6, sounddevice, Silero VAD, faster-whisper/CTranslate2, Resemblyzer speaker verification, F5-TTS, Windows SAPI fallback. |
| Screen and camera | Ask about a visible error or UI, read the active window, or use the webcam for a visual question. Optional presence and wave detection can start a check-in. | MSS, perceptual hashing, OpenCV, foreground-window tracking, and Qwen3-VL via Ollama. |
| Conversation and memory | Continue a discussion, recall prior work and preferences, update remembered facts, or reset the current conversation. | Recent turns and compressed session notes plus SQLite facts and episodes, Nomic embeddings, cosine retrieval, and deduplication and supersession. |
| Tools and desktop control | Inspect the screen, list processes and windows, read or edit permitted files, operate supported app controls, and manage lighting. | 17 registered function schemas, explicit-action checks, Win32, UI Automation, and a visible desktop cursor. |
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
- **Local inference and grounding.** `qwen3-vl:8b-instruct` streams text and function calls from Ollama with a default 8,192-token context. Stable prompt instructions allow prefix caching. The current turn receives relevant screenshots, camera frames, and recalled facts. Conversation history stores text. Long-form replies can continue across generation limits.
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

Install [Ollama](https://ollama.com/), [uv](https://docs.astral.sh/uv/), and a compatible NVIDIA driver on Windows. Use Python 3.11 and the dependencies in `requirements.txt`.

```powershell
uv venv .venv --python 3.11
uv pip install -r requirements.txt --python .venv\Scripts\python.exe --native-tls --index-strategy unsafe-best-match
powershell -ExecutionPolicy Bypass -File scripts\setup_ollama.ps1
.\run_jarvis.bat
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

## Validation

The following checks can run independently of a full voice or media session. The phone check uses loopback, and the publishing check fakes external services. The browser guard test requires a Playwright-compatible browser.

```powershell
.venv\Scripts\python.exe -X utf8 scripts\wake_gate_test.py
.venv\Scripts\python.exe -X utf8 scripts\team_workspace_test.py
.venv\Scripts\python.exe -X utf8 scripts\phone_chat_test.py
.venv\Scripts\python.exe -X utf8 scripts\guard_test.py
.venv\Scripts\python.exe -X utf8 scripts\publish_dedupe_test.py
```

The checks cover wake gating and speaker rejection, desktop routing and agent scheduling, phone authentication and message forwarding, guarded browser actions, and idempotent publishing retries. [`scripts/smoke_test.py`](scripts/smoke_test.py) and [`scripts/long_reply_test.py`](scripts/long_reply_test.py) exercise local Ollama with an installed model. Logs record voice, model, and job timings. Word error rate, speaker false-accept rates, visual grounding accuracy, and benchmarked agent task success are open evaluation areas.

## Resume bullets

**BuddyAI (JARVIS) | Local Multimodal AI Copilot**

*Python, PyTorch/CUDA, Ollama, Qwen3-VL, Playwright, FastAPI, SQLite*

Choose the bullets that match the role:

- **Applied AI and real-time systems.** Built a local voice-and-vision copilot for Windows using CUDA speech recognition, Qwen3-VL, and streaming speech. Measured **614 ms median and 1.65 s p90** from turn start to first sentence queued for speech across **100** logged turns on a single 16 GB GPU.
- **AI agents and orchestration.** Designed a dependency-aware scheduler for **3 simultaneous jobs**, **6 browser workers**, and **12 tasks per plan**, with shared findings, cancellable workers, reviewer handoffs, and separate resource budgets for browsing and inference.
- **Retrieval and tool use.** Built a local memory system with SQLite, Nomic embeddings, cosine retrieval, and fact supersession. Integrated **17 function schemas** for grounded desktop, browser, scheduling, and media workflows.
- **ML systems and media.** Built a local video pipeline with screen-informed proposals and human approval, checkpointed ComfyUI jobs, reference-guided generation, segmented motion transfer, and FFmpeg export.
- **Reliability and product engineering.** Added token-authenticated WebSocket phone access, browser profile recovery, and regression tests for wake gating, worker scheduling, action guards, and publish deduplication.

## License

See [LICENSE](LICENSE). Model weights and optional external tools have their own terms.
