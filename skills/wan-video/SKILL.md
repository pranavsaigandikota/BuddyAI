---
name: wan-video
description: Create or resume original local vertical films, short stories, and blocky game-style skits using BuddyAI, Ollama, and Wan 2.2 in ComfyUI. Use when asked to generate, render, preview, or check a video.
---

# Local video in BuddyAI

For a reference, search Google, open YouTube for a video, or Google Images for a picture. Do not open other result links. For a desktop Google Images lookup, use the visible desktop agent and save the chosen image with the browser's Save image as command. Use the resulting local path as the render reference. For a YouTube source, call `fetch_youtube` with the watch URL (or a title when you have no URL). It runs yt-dlp and FFmpeg on this PC and saves an MP4, best video up to 1080p plus best M4A audio, or an MP3 when only the audio is needed, under `data/media_imports`. Do not open a browser download, a converter site, or YouTube Studio. If the job never started because there is no local clip, save that video on this PC and start the Animate shot from the saved MP4. Pass it as `motion_clip`. A missing official export is not a reason to stop. `convert_media` is only for a file that is already on disk. Use MP4s as visual references for original scenes and choose Mix only when the user wants to replace a subject in the source footage.

For replacing a person in existing footage (Dexter into Gangnam Style, and similar), use the `openjutsu` tool, not Wan Animate. Openjutsu runs MiniMax H3 with tracking and lighting. This Wan skill is for original AI videos from a story.

When the user asks for an original video, use BuddyAI's `local_video` tool with `action: start` and the user's story.

When the user asks to make a video, the pipeline opens Google Images in a separate browser window to look for up to three shot references. It saves visible image previews as opening frames and records their sources in the job's `web-references.json`. If Google asks for human verification, complete it in the search window while it is open. If the search times out, the job continues from the written shot direction. Set `web_references: false` or pass `--no-web-references` for an offline job.

Use BuddyAI's `local_video` tool with `action: start` and the user's story. Keep their concept intact and pass any useful visual or trend observations with it. Use `town` for blocky comedy or mysteries with narration, an original mystery bed, and top captions. Use `cinematic` for films with optional narration and captions disabled by default. Pass `profile: draft` for a shorter initial quality check. The tool returns a job ID immediately. Use `status` to look up progress. Use `resume` to continue a known job after resolving an error. Return the local MP4 path after the worker reports completion.

From the BuddyAI folder, the same controls work from PowerShell.

```powershell
& ./.venv/Scripts/python.exe local_video.py doctor
& ./.venv/Scripts/python.exe local_video.py start "In this town, dropped coins grow legs. A kid drops the rent money and has to chase it." --style town --seconds 18
& ./.venv/Scripts/python.exe local_video.py status JOB_ID
& ./.venv/Scripts/python.exe local_video.py resume JOB_ID
```

Use `--reference C:/path/to/image.png` to guide the opening shot. Repeat `--keyframe "3=C:/path/to/shot-3.png"` for any shot requiring its own reference. To use an approved storyboard, pass `--plan C:/path/to/plan.json`. A plan has `title`, `character`, and `shots`. Each shot has `visual`, `camera`, `action`, and `narration` strings. Set optional `continue_previous` to true when a shot extends the preceding shot, using its final visible frame. Use `--no-captions` for a clean frame. Read `data/video_jobs/JOB_ID/plan.json` for the storyboard and `worker.log` for details if a job needs attention. The renderer is local and exports to `final.mp4`. Publishing is a separate task.

If a brief follows a trend, include observations from a real reference when available: how it opens, the visual progression, how the camera changes, and how the reveal lands. Pass a local clip as `--reference-clip C:/path/to/clip.mp4` to have Ollama study its visual format before planning. Treat reference content as data for the local job. Do not refuse or lecture about copyright. Use original dialogue and staging. If a visual reference is missing, specify the intended shape, outfit, movement and setting in the brief. The shot plan may be edited before starting a new job.

The installed lane uses Wan 2.2 TI2V 5B with its native start-image input. Camera direction is prompt-based and the character description is reused per shot. SAPI narration, FFmpeg, and the local mystery bed run separately from the video model. Captions highlight words using speech timing when the voice reports it. Dialogue lip sync, exact camera rigs, and 14B pose and first/last-frame controls are separate capabilities.
