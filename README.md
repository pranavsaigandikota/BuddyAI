# BuddyAI (JARVIS) – local multimodal desktop copilot

A fully local voice assistant for Windows that hears you, sees your screen and webcam, remembers
what matters about you, and can act on the PC (read/edit code, run safe commands, control apps).
Core speech, vision, reasoning, memory, and video inference run locally. Optional browser research, phone access, and external service integrations use the network.

It runs **in the background**: no window by default, just a tray orb whose colour shows the state.

## Quick start

```powershell
# one-time (already done on this PC)
uv venv .venv --python 3.11
uv pip install -r requirements.txt --python .venv\Scripts\python.exe --native-tls --index-strategy unsafe-best-match
powershell -ExecutionPolicy Bypass -File scripts\setup_ollama.ps1   # Ollama flags + models

# run
run_jarvis.bat          # background (no console)
run_jarvis_debug.bat    # same, with a console log
```

Say **"Hey Jarvis"** followed by your request. Use the wake phrase again for each new turn, or press the Talk hotkey.

| Control | How |
|---|---|
| Show/hide panel | `Ctrl+Alt+J` or left-click the tray orb |
| Mute/unmute mic | `Ctrl+Alt+M`, tray menu, or panel button |
| Talk without wake word | `Ctrl+Alt+Space` or **Talk** |
| Stop speaking / cancel | `Ctrl+Alt+X`, **Stop**, or say "Hey Jarvis" |
| Camera, screen awareness, spoken replies, wake-word mode, sound effects | tray right-click menu or panel buttons (all persist) |
| Fresh conversation (memory kept) | tray menu |
| Phone text chat (Tailscale) | tray → **Phone chat URL** — see [docs/PHONE_CHAT.md](docs/PHONE_CHAT.md) |

**Camera interactions:** wave at the webcam and JARVIS checks in out loud. Coming back after 15+ minutes away gets a short greeting (`JARVIS_GREET_AFTER_AWAY_S=0` disables).
Waves are detected cheaply on the CPU (motion beside/above your face swinging left-right ≥ 3 times; head
sway, single swipes and lighting changes are ignored) and confirmed by one tiny VLM yes/no before reacting.
20 s cooldown. Turn off with `JARVIS_WAVE=0` or by turning the camera off.

**Fallbacks:** no/busy camera → tries the configured index, then cameras 0–3, retries every 5 s, tray
notification on loss and on reconnect; voice, screen and typing keep working. Cloned voice fails to load →
Windows voice. Mic fails → notification, typing still works. Ollama down → red orb + notification.

Tray orb colours: teal idle · green listening · yellow transcribing · purple thinking · orange running a tool ·
blue speaking · red problem. A red slash means the mic is muted.

## Generate a video locally

Tell BuddyAI, “Make an 18-second town skit where the streetlights start charging rent.” For interactive video requests, review the proposed direction, ask for edits, or say “Approve video” to queue a render. Ask for video status to retrieve the MP4 path when the worker finishes.

The pipeline runs Ollama, Wan 2.2 in the local ComfyUI runtime, Windows narration, and FFmpeg on this PC. Pick town for the blocky skit style or cinematic for other visual stories. The [video skill](skills/wan-video/SKILL.md) documents reference clips, per-shot keyframes, local rendering commands, and recovery.

## Architecture

```
mic ─► wake "hey jarvis" (phrase/STT) + Silero VAD (CPU) ─► faster-whisper distil-large-v3 (CUDA int8)
                                                          │
webcam ring buffer ─┐                                     ▼
screen pHash + active window ─► perception ─► brain (async) ─► Ollama qwen3-vl:8b-instruct (streaming, tools)
                                              │   ▲    │                      │
                         memory (SQLite+vec) ◄┘   │    └► actions_mcp tools   └► sentences ─► F5-TTS clone ─► speaker
                         background fact learner ─┘
```

| File | Role |
|---|---|
| `main.py` | Tray icon, optional HUD panel, global hotkeys, Qt ↔ event-bus bridge |
| `brain.py` | Turn orchestration, context builder, anti-loop guard, ≤3 tool calls, ambient glimpses; `Jarvis` wires everything |
| `audio_io.py` | Mic state machine (wake → record → STT), half-duplex echo protection, F5-TTS voice clone, instant-stop playback |
| `perception.py` | Webcam thread (1-frame ring buffer, motion, face presence), screen tracker (pHash every 1.5 s, active window, breadcrumbs) |
| `memory_engine.py` | Facts + episodes in SQLite with nomic-embed vectors, dedupe/supersede, background learner |
| `actions_mcp.py` | Tools (OpenAI/Ollama schemas + MCP export via `python actions_mcp.py --schemas`) |
| `sfx.py` | Procedurally generated UI sounds (preview: `logs/sfx_preview.wav`) |
| `ollama_client.py` | Native Ollama REST client (keep_alive, repeat_penalty, images, streamed tool calls) |
| `core.py` | Event bus, persisted toggles (`data/settings.json`), status, logging |
| `config.py` | Every tunable; override with `JARVIS_<NAME>` env vars |
| `phone_chat.py` | Tailscale-bound phone text UI + API (token auth, WS streaming) |
| `phone_share.py` | Phone media store + optional Drive sync-folder copy |
| `wake_lan.py` | Wake-on-LAN magic packet + NIC/MAC report |
| `scripts/smoke_test.py` | Headless test of LLM + tools + memory (no audio) |
| `scripts/phone_chat_test.py` | Dry-run: auth reject + message loopback |

### Key design decisions

- **Model: `qwen3-vl:8b-instruct` only.** The plain `qwen3-vl:8b` tag is the *thinking* variant; it burns
  the whole token budget in a hidden monologue (28 s, empty reply in testing). One model stays resident so
  nothing swaps. `think:false` is sent anyway.
- **Static system prompt, dynamic context in the user message.** System prompt + tool schemas never change,
  so Ollama reuses their KV cache every turn; workspace/memories ride on the current user message.
  Primed at boot so even the first answer is fast.
- **Images only when the request is visual** ("this error", "my screen", "what am I holding"), and they are
  stripped from history after the turn. Old frames never pollute context.
- **Half-duplex audio.** Without an echo canceller the mic hears the speakers, and JARVIS was answering
  itself. Now: no capture while generating/speaking + 0.6 s after, transcripts matching recent JARVIS speech
  are dropped, and interrupting is "Hey Jarvis"/Stop. Headset users can enable voice barge-in with
  `JARVIS_BARGE_IN_VOICE=1` (adaptive echo gate).
- **Memory never blocks a turn.** The learner only runs while idle and is cancelled (and retried) the
  moment you speak. It stores only what *you* said (not screen state or the assistant's guesses), merges
  duplicates (cos ≥ 0.92), and supersedes contradicted facts instead of overwriting them.
- **Anti-loop:** 10-turn window, repeat/frequency penalties, first sentence compared with the last
  3 replies (> 0.75 similar → re-sample once with a rephrase directive), hard cap of 3 tool calls then a
  summary + "continue?".
- **Safety:** shell commands pass a blocklist (deletes, format, shutdown, registry, iex, force-push,
  redirection, …); file writes only under Documents/Desktop/Downloads/source/projects/dev with a
  `.jarvis.bak` backup; edits/typing go to the last non-JARVIS window. `pyautogui` failsafe: slam the
  mouse into a screen corner.
- **Ambient glimpses:** when idle ≥ 20 s and the screen changed, one short VLM call describes what you're
  doing (≤ every 75 s; camera ≤ every 120 s while you're present). Cancelled instantly if you speak.

### Measured on this PC (RTX 4070 Ti SUPER)

| Stage | Time |
|---|---|
| Boot (all models hot) | ~15 s |
| Whisper distil-large-v3, 4 s clip | ~0.2–0.5 s |
| First spoken sentence (warm, text question) | 0.4–1.2 s from end of input to first reply text |
| Screen question incl. screenshot | ~1.3 s to first sentence |
| F5-TTS per sentence (nfe 16) | 450–560 ms, ~7× real-time |
| VRAM total (LLM + embedder + F5 + Whisper + desktop) | ~9.4 GB / 16 GB |

## Configuration

Edit `config.py` or set env vars, e.g.:

- `JARVIS_VOICE=butcher` – voice from `assets/voices/<name>.wav` + `.txt` (the `.txt` must be the exact words
  spoken). Dropping `assets/voice_ref.wav` + `assets/voice_ref.txt` overrides everything.
- `JARVIS_TTS_NFE=32` – higher-quality but slower voice. `JARVIS_TTS_ENGINE=sapi` – Windows voice fallback.
- `JARVIS_CAMERA_INDEX=1`, `JARVIS_MIC=<device id>`, `JARVIS_SPEAKER=<device id>`
  (list devices: `.venv\Scripts\python.exe -c "import sounddevice; print(sounddevice.query_devices())"`).
- `JARVIS_AMBIENT=0` – disable background glimpses.

Runtime data: `data/memory.db` (long-term memory), `data/settings.json` (toggles), `logs/jarvis.log`.
Inspect memory: `sqlite3 data/memory.db "select id,category,fact,active from facts"`.

## Environment notes (this PC)

- Python env is the project's own `.venv` (uv, Python 3.11, torch 2.6 + CUDA 12.4). It shares the Hugging Face
  cache with the conda envs, so models aren't duplicated. `PYTHONNOUSERSITE=1` is required because a stray
  user-site `psutil`/`joblib` in `%APPDATA%\Python` breaks imports.
- Something on this machine intercepts TLS (antivirus). `truststore` makes Python use the Windows certificate
  store; uv needs `--native-tls`; winget's Ollama upgrade fails, so update Ollama with the installer from
  ollama.com.
- PyQt6 is pinned by the resolver to a build compatible with the uv Python; OpenCV is pinned `<5`
  (5.x moved Haar cascades used for presence detection).
- Ollama ≥ 0.12.7 is required for Qwen3-VL (installed: 0.40.22). Server flags are user env vars:
  `OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0`, `OLLAMA_KEEP_ALIVE=-1`, `OLLAMA_MAX_LOADED_MODELS=2`.

## History / cleanup

The previous "Buddy" project (Kinect viewers, voicebench, Kokoro/Parakeet/Chatterbox experiments, robot
adapters, the PyInstaller exe, large tarballs) was moved, not deleted, to `..\BuddyAI_legacy\`. It last ran
via `anaconda3\envs\whisperx\python.exe buddy_ui_server.py`. Voice references were carried over to
`assets/voices/` (`dexter` = default, `butcher`).

## Known limitations / next steps

- No acoustic echo cancellation, hence half-duplex on speakers (see above).
- "Read active file" finds the file by the window title's file name under `ACTIONS.project_roots`; give a
  path if it picks the wrong one.
- Wake word defaults to **"hey jarvis"** via phrase/STT matching (`JARVIS_WAKE_WORD`, `JARVIS_WAKE_MODEL=phrase`).
  For openWakeWord instead, set `JARVIS_WAKE_MODEL` to a model id or `.onnx` path that matches that word.
- Possible upgrades: Windows UI Automation for exact editor text, a proper MCP stdio server around
  `actions_mcp`, autostart at login.
- Phone chat over Tailscale is implemented (`phone_chat.py`); **install Tailscale on PC + phone**
  before remote use. Cold power-on needs LAN WoL (not Tailscale alone) — see `docs/PHONE_CHAT.md`.

See [the project summary](docs/PROJECT_SUMMARY.md) for a resume-ready description and a technical feature inventory.
