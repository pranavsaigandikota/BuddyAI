"""Drive Openjutsu for character replacement in video.

Openjutsu lives at Documents/openjutsu. It needs ComfyUI on 8188 with custom nodes
(Noise Studio's 8190 instance keeps custom nodes off for Wan). Buddy starts the
Openjutsu Comfy, the API proxy, and the Next app, then posts a simple swap job.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
import urllib.error
import sys
import shutil
import urllib.request
from pathlib import Path

log = logging.getLogger("jarvis.openjutsu")

ROOT = Path(__file__).resolve().parent
OPENJUTSU = Path.home() / "Documents/openjutsu"
NOISE = Path.home() / "Documents/ChatGPT/Pranav/ai_music_studio"
COMFY_PY = NOISE / "python313/python.exe"
COMFY_LAUNCH = NOISE / "launch_openjutsu_comfy.py"
PROXY_PY = OPENJUTSU / ".venv-proxy/Scripts/python.exe"
COMFY_URL = "http://127.0.0.1:8188"
PROXY_URL = "http://127.0.0.1:8189"
APP_URL = "http://127.0.0.1:3000"
JOBS = ROOT / "data/openjutsu_jobs"
MEDIA = ROOT / "data/media_imports"

# Models already on this PC, or the Openjutsu defaults when present.
DEFAULT_MODEL = "minimax_h3_ref2va_pruned_int8_convrot.safetensors"
DEFAULT_LORA = "minimax_h3_DMAD_4step_full_lora_avg_rank_39_bf16.safetensors"
FALLBACK_LORA = "minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors"
DEFAULT_TEXT = "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"
DEFAULT_DESCRIBER = "qwen3vl_8b_int8_convrot.safetensors"
DEFAULT_VIDEO_VAE = "minimax_h3_video_vae_int8_convrot.safetensors"
DEFAULT_AUDIO_VAE = "minimax_h3_audio_vae_fp32.safetensors"
MODELS = Path(os.environ.get("LOCALAPPDATA", "")) / "Comfy-Desktop/ComfyUI-Shared/models"

# Short spoken lines Buddy should treat as a full Openjutsu swap, not a Wan proposal.
DEXTER_BODY = NOISE / "input/dexter_portrait_body.jpg"
# Prefer a trimmed H264 upload when present (full YouTube file can exceed proxy limits).
GANGNAM_LOCAL = MEDIA / "gangnam_style_120s_upload.mp4"
GANGNAM_FULL = MEDIA / "9bZkp7q19f0.mp4"
# Openjutsu UI hard-caps H3 clip length at 15 s (CLIP_SECONDS.max); 6 s is its 16 GB-safe default.
OPENJUTSU_MAX_CLIP = 15.0
OPENJUTSU_DEFAULT_CLIP = 6.0
BIT_STALL_TIMEOUT = 45 * 60
MERGE_XFADE = 0.5
CHARACTER_SWAP_LINE = re.compile(
    r"(?:\bdexter(?:\s+morgan)?\b.{0,80}\bgangnam(?:\s+style)?\b"
    r"|\bgangnam(?:\s+style)?\b.{0,80}\bdexter(?:\s+morgan)?\b"
    r"|\b(?:put|swap|replace|insert)\b.{0,100}\b(?:into|in)\s+(?:the\s+)?gangnam(?:\s+style)?\b)",
    re.I,
)


def doctor() -> dict:
    """What Buddy needs before an Openjutsu swap can run."""
    checks = {
        "openjutsu": OPENJUTSU.is_dir(),
        "comfy_launch": COMFY_LAUNCH.is_file(),
        "comfy_python": COMFY_PY.is_file(),
        "app_built": (OPENJUTSU / ".next").is_dir() or (OPENJUTSU / "node_modules").is_dir(),
        "comfy_8188": _up(COMFY_URL + "/system_stats"),
        "proxy_8189": _up(PROXY_URL + "/") or _up(PROXY_URL + "/system_stats") or _http_alive(PROXY_URL + "/"),
        "app_3000": _up(APP_URL + "/"),
        "gangnam_local": GANGNAM_LOCAL.is_file(),
        "dexter_body": DEXTER_BODY.is_file(),
    }
    for folder, name, key in (
        ("diffusion_models", DEFAULT_MODEL, "h3_model"),
        ("text_encoders", DEFAULT_DESCRIBER, "describer"),
        ("text_encoders", DEFAULT_TEXT, "h3_text"),
        ("vae", DEFAULT_VIDEO_VAE, "video_vae"),
        ("vae", DEFAULT_AUDIO_VAE, "audio_vae"),
    ):
        checks[key] = (MODELS / folder / name).is_file()
    checks["speed_lora"] = (MODELS / "loras" / DEFAULT_LORA).is_file() or (MODELS / "loras" / FALLBACK_LORA).is_file()
    vram_total, vram_free = _vram_mb()
    if vram_total is not None:
        checks["vram_total_mb"] = vram_total
        checks["vram_free_mb"] = vram_free
        checks["vram_ok"] = vram_free >= 10240
    checks["media_tools"] = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
    checks["sam"] = any(MODELS.rglob("sam3.1_multiplex*.safetensors"))
    checks["installed"] = all(checks[k] for k in ("media_tools","sam","comfy_python","app_built","openjutsu", "comfy_launch", "h3_model", "describer", "h3_text", "video_vae", "audio_vae", "speed_lora"))
    checks["ready"] = all(checks.get(k) for k in ("installed","comfy_8188","proxy_8189","app_3000","vram_ok"))
    return checks


def _vram_mb() -> tuple[int | None, int | None]:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.total,memory.free", "--format=csv,noheader,nounits"],
            text=True, timeout=5,
        ).strip().splitlines()[0]
        total, free = (int(x.strip()) for x in out.split(",")[:2])
        return total, free
    except Exception:
        return None, None


def is_character_swap_line(text: str) -> bool:
    """True for short lines like 'Dexter Gangnam Style' that mean a full Openjutsu swap."""
    return bool(CHARACTER_SWAP_LINE.search((text or "").strip()))


def dexter_gangnam(bit_seconds: float | None = None, total_seconds: float = 60) -> dict:
    """Dexter into Gangnam Style: 16 GB-safe Openjutsu clips, crossfade merge, original audio.

    Caps at one minute by default (10 x 6 s Openjutsu clips at 736p / motion 768).
    """
    if not DEXTER_BODY.is_file():
        raise FileNotFoundError(f"Missing standing Dexter photo: {DEXTER_BODY}")
    video = GANGNAM_LOCAL if GANGNAM_LOCAL.is_file() else GANGNAM_FULL
    if not video.is_file():
        from local_video import fetch_youtube
        saved = fetch_youtube("https://www.youtube.com/watch?v=9bZkp7q19f0", "mp4")
        video = Path(saved["output"])
    return start_bits(
        str(video),
        str(DEXTER_BODY),
        role="the singer",
        total_seconds=total_seconds,
        bit_seconds=float(bit_seconds or OPENJUTSU_DEFAULT_CLIP),
        target="person",
        resolution="736p",
        no_lip_sync=True,
        motion=768,
        audio_source=str(video),
    )


def start_bits(
    video: str,
    character: str,
    role: str = "",
    total_seconds: float = 30,
    bit_seconds: float | None = None,
    start_at: float = 0,
    target: str = "person",
    resolution: str = "736p",
    no_lip_sync: bool = True,
    motion: int = 768,
    audio_source: str | None = None,
    mode: str = "simple",
    vertical: bool = False,
    face_reference: str | None = None,
) -> dict:
    """Submit one segment and let a background worker finish the timeline."""
    video_path = Path(video).resolve(strict=True)
    character_path = Path(character).resolve(strict=True)
    for path in JOBS.glob("*/status.json"):
        current = json.loads(path.read_text("utf8"))
        if current.get("state") in {"queued","generating","running"}:
            raise RuntimeError("Existing job: " + path.parent.name)
    audio_path = Path(audio_source).resolve(strict=True) if audio_source else video_path
    if not subprocess.check_output(["ffprobe","-v","error","-select_streams","a:0","-show_entries","stream=index","-of","csv=p=0",str(audio_path)]).strip():
        raise ValueError("No source soundtrack")
    bit = min(OPENJUTSU_MAX_CLIP, max(2.5, float(bit_seconds or OPENJUTSU_MAX_CLIP)))
    total = float(total_seconds or 30)
    origin = max(0.0, float(start_at or 0))
    if not 2.5 <= total <= 60 or min(map(_probe_duration,(video_path,audio_path))) + .05 < origin + total:
        raise ValueError("Need 2.5-60 seconds within source video and audio")
    health = ensure()
    if not all(health[key] for key in ("installed", "comfy_8188", "proxy_8189", "app_3000")):
        raise RuntimeError("OpenJutsu services are unavailable. Check doctor output.")
    seed = int(time.time()) % 0xFFFFFFFF
    JOBS.mkdir(parents=True, exist_ok=True)
    batch = JOBS / f"{int(time.time())}_bits_{video_path.stem[:18]}"
    bits_dir = batch / "bits"
    bits_dir.mkdir(parents=True)
    plan = []
    t = origin
    index = 0
    while t < origin + total - 0.05:
        length = min(bit, origin + total - t)
        if 0 < origin + total - t - length < 2.5:
            length = (origin + total - t)/2
        clip = bits_dir / f"bit_{index:02d}.mp4"
        _ffmpeg_cut(video_path, clip, t, length)
        plan.append({"index": index, "start": t, "length": length, "clip": str(clip)})
        t += length
        index += 1
    audio_path = Path(audio_source).resolve() if audio_source else video_path
    (batch / "plan.json").write_text(json.dumps({
        "video": str(video_path), "character": str(character_path), "role": role,
        "target": target, "no_lip_sync": no_lip_sync, "seed": seed, "mode": mode,
        "clip_seconds": OPENJUTSU_MAX_CLIP,
        "audio_source": str(audio_path), "audio_start": origin, "audio_length": total,
        "resolution": resolution, "motion": motion, "bit_seconds": bit, "total_seconds": total,
        "vertical": vertical,
        "face_reference": str(Path(face_reference).resolve(strict=True)) if face_reference else None,
        "bits": plan,
    }, indent=2), encoding="utf-8")
    (batch / "status.json").write_text(json.dumps({
        "job_id": batch.name, "state": "queued", "kind": "bits",
        "bits_total": len(plan), "bits_done": 0, "app": APP_URL,
    }, indent=2), encoding="utf-8")
    log.info("openjutsu bits batch %s: %d x %.1fs @ clip=%ss", batch.name, len(plan), bit, OPENJUTSU_MAX_CLIP)
    try:
        _spawn([sys.executable, str(Path(__file__).resolve()), "--monitor", batch.name], ROOT, "batch-worker.log")
        return status(batch.name)
    except Exception as exc:
        fail_batch(batch, exc)
        raise


def fail_batch(batch, exc):
    path = batch / "status.json"
    data = json.loads(path.read_text("utf8"))
    if data["state"] not in {"complete","cancelled"}:
        data.update(state="failed",error=str(exc))
        path.write_text(json.dumps(data),"utf8")


def gpu_reserved():
    for path in JOBS.glob("*_bits_*/status.json"):
        try:
            if json.loads(path.read_text("utf8")).get("state") in {"queued", "generating"}:
                return True
        except (OSError, ValueError):
            continue
    return False


def release_buddy_models():
    from config import LLM

    host = LLM.host.rstrip("/")
    models = _get_json(f"{host}/api/ps")["models"]
    names = {name.removesuffix(":latest") for name in (LLM.model, LLM.embed_model)}
    for model in models:
        name = model["name"]
        if name.removesuffix(":latest") not in names:
            continue
        request = urllib.request.Request(
            f"{host}/api/generate",
            data=json.dumps({"model": name, "keep_alive": 0}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            response.read()


def monitor(job_id):
    batch = JOBS/job_id
    try:
        if (_vram_mb()[1] or 0) < 10240:
            release_buddy_models()
            from local_video import COMFY as wan_comfy
            for server in (COMFY_URL, wan_comfy):
                try:
                    queue = _get_json(server + "/queue")
                    if queue["queue_running"] or queue["queue_pending"]:
                        continue
                    request = urllib.request.Request(
                        server + "/free", data=b'{"unload_models":true,"free_memory":true}',
                        headers={"Content-Type": "application/json"},
                    )
                    with urllib.request.urlopen(request, timeout=15):
                        pass
                except (OSError, ValueError):
                    continue
        for _ in range(15):
            if (_vram_mb()[1] or 0) >= 10240:
                break
            time.sleep(2)
        else:
            raise RuntimeError("OpenJutsu needs 10 GiB of free VRAM after releasing Buddy's models.")
        count = len(json.loads((batch/"plan.json").read_text("utf8"))["bits"])
        deadline = time.monotonic() + count * 2 * (BIT_STALL_TIMEOUT + 180)
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError("Monitor timed out. Check Comfy queue before retrying.")
            time.sleep(8)
            if json.loads((batch/"status.json").read_text("utf8"))["state"] in {"complete","failed","cancelled"}:
                return
            if run_bits(job_id, one_bit=True)["state"] in {"complete","failed","cancelled"}:
                return
    except Exception as exc:
        fail_batch(batch, exc)
        raise


def run_bits(job_id: str, one_bit: bool = False) -> dict:
    """Continue a bits batch: finish remaining segments, then merge.

    one_bit=True queues at most one unfinished segment and returns so the caller can poll.
    """
    import shutil

    batch = JOBS / job_id
    plan = json.loads((batch / "plan.json").read_text(encoding="utf-8"))
    status_path = batch / "status.json"
    data = json.loads(status_path.read_text(encoding="utf-8"))
    character = plan["character"]
    role = plan.get("role") or ""
    outputs: list[Path] = []
    for entry in plan["bits"]:
        bit_id = entry.get("job_id")
        bit_out = Path(entry["clip"]).with_name(f"out_{entry['index']:02d}.mp4")
        if bit_out.is_file() and bit_out.stat().st_size > 10_000:
            outputs.append(bit_out)
            continue
        if bit_id:
            info = status(bit_id)
            if info.get("state") == "complete" and info.get("output"):
                src = Path(info["output"])
                if plan.get("face_reference") and not entry.get("face_job_id"):
                    face = start(str(src), plan["face_reference"], seconds=0, mode="face",
                                 clip_seconds=3, seed=plan.get("seed"))
                    entry.update(base_job_id=bit_id, job_id=face["job_id"], face_job_id=face["job_id"])
                    (batch / "plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
                    data.update(state="generating", phase="face", current_bit=face["job_id"],
                                bits_done=len(outputs), openjutsu_id=face["openjutsu"].get("id"))
                    status_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
                    return {"job_id": job_id, "folder": str(batch), **data}
                if src.resolve() != bit_out.resolve():
                    shutil.copy2(src, bit_out)
                outputs.append(bit_out)
                entry["output"] = str(bit_out)
                (batch / "plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
                continue
            if info.get("state") not in {"failed", "cancelled"}:
                data.update({
                    "state": "generating", "kind": "bits", "bits_done": len(outputs),
                    "bits_total": len(plan["bits"]), "current_bit": bit_id,
                    "openjutsu_id": info.get("openjutsu_id"), "app": APP_URL,
                })
                status_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
                return {"job_id": job_id, "folder": str(batch), **data}
            data["state"] = "failed"
            data["error"] = info.get("error") or f"Bit {entry['index']} failed"
            status_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            return {"job_id": job_id, "folder": str(batch), **data}

        queued = start(
            entry["clip"],
            character,
            role=role,
            seconds=0,
            start_at=0,
            target=plan.get("target") or "person",
            resolution=plan.get("resolution") or "1080p",
            no_lip_sync=bool(plan.get("no_lip_sync", True)),
            motion=int(plan.get("motion") or 1376),
            clip_seconds=float(plan.get("clip_seconds") or OPENJUTSU_MAX_CLIP),
            seed=plan.get("seed"),
            mode=plan.get("mode", "simple"),
        )
        entry["job_id"] = queued["job_id"]
        (batch / "plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
        data.update({
            "state": "generating", "kind": "bits", "phase": "swap",
            "bits_done": len(outputs), "bits_total": len(plan["bits"]),
            "current_bit": queued["job_id"],
            "openjutsu_id": queued["openjutsu"].get("id"),
            "app": APP_URL,
        })
        status_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        if one_bit:
            return {"job_id": job_id, "folder": str(batch), **data}
        finished = _wait_job(queued["job_id"], timeout=BIT_STALL_TIMEOUT + 120)
        if finished.get("state") != "complete" or not finished.get("output"):
            data["state"] = "failed"
            data["error"] = finished.get("error") or f"Bit {entry['index']} failed"
            status_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            return {"job_id": job_id, "folder": str(batch), **data}
        shutil.copy2(finished["output"], bit_out)
        entry["output"] = str(bit_out)
        (batch / "plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
        outputs.append(bit_out)
        data["bits_done"] = len(outputs)
        status_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    merged = batch / "final.mp4"
    _ffmpeg_merge_bits(
        outputs,
        merged,
        lengths=[e["length"] for e in plan["bits"]],
        vertical=plan.get("vertical", False),
        audio_from=Path(plan["audio_source"]) if plan.get("audio_source") else None,
        audio_start=float(plan.get("audio_start") or 0),
        audio_length=float(plan.get("audio_length") or plan.get("total_seconds") or 0),
    )
    data.update({
        "state": "complete", "kind": "bits", "output": str(merged),
        "bits_done": len(outputs), "bits_total": len(plan["bits"]), "app": APP_URL,
    })
    status_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return {"job_id": job_id, "folder": str(batch), "output": str(merged), **data}


def ensure() -> dict:
    """Start Comfy 8188, the proxy, and the Openjutsu app when they are down."""
    status = doctor()
    if not status["openjutsu"]:
        raise RuntimeError(f"Openjutsu is not installed at {OPENJUTSU}. Clone https://github.com/D3voz/openjutsu.git there.")
    if not status["installed"]:
        missing = [k for k, ok in status.items() if not ok and k != "ready"]
        raise RuntimeError("Openjutsu is missing pieces: " + ", ".join(missing))
    if not status["comfy_8188"]:
        _spawn([str(COMFY_PY), "-u", str(COMFY_LAUNCH)], NOISE, "openjutsu-comfy.log")
        _wait(COMFY_URL + "/system_stats", 180, "Openjutsu ComfyUI")
    _ensure_proxy()
    _ensure_app()
    return doctor()


def start(video: str, character: str, role: str = "", seconds: float = 60, start_at: float = 0,
          target: str = "person", resolution: str = "736p", no_lip_sync: bool = True,
          motion: int = 768, clip_seconds: float = OPENJUTSU_DEFAULT_CLIP, seed: int | None = None,
          mode: str = "simple") -> dict:
    """Queue a simple Openjutsu character swap. Returns a Buddy job folder id.

    Defaults to a 16 GB-safe recipe: DMAD 6-step, 736p, motion 768, 6 s clips, nvfp4 32B text encoder, 8B describer.
    """
    video_path = Path(video).resolve(strict=True)
    character_path = Path(character).resolve(strict=True)
    if video_path.suffix.lower() not in {".mp4", ".mov", ".mkv", ".webm", ".avi"}:
        raise ValueError("Supply a local video file.")
    if character_path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
        raise ValueError("Supply a character photo.")
    ensure()
    length = max(0.0, float(seconds or 0))
    if length and length < 2:
        length = 2.0
    JOBS.mkdir(parents=True, exist_ok=True)
    job = JOBS / f"{int(time.time())}_{video_path.stem[:24]}"
    job.mkdir(parents=True)
    lora = DEFAULT_LORA if (MODELS / "loras" / DEFAULT_LORA).is_file() else FALLBACK_LORA
    motion_size = 1376 if int(motion or 0) not in {512, 768, 1376} else int(motion)
    clip = min(OPENJUTSU_MAX_CLIP, max(2.5, float(clip_seconds or OPENJUTSU_MAX_CLIP)))
    payload = {
        "mode": mode,
        "start": str(float(start_at or 0)),
        "length": str(length),
        "role": (role or "").strip(),
        "resolution": resolution or "1080p",
        "motion": str(motion_size),
        "hat_fix": "false",
        "no_lip_sync": "true" if no_lip_sync else "false",
        "margin": "normal",
        "target": (target or "person").strip() or "person",
        "seed": str(int(seed if seed is not None else time.time()) % 0xFFFFFFFF),
        "clip_seconds": str(clip),
        "model": DEFAULT_MODEL,
        "steps": "6",
        "lora": lora,
        "lora_strength": "1",
        "lora_speed": "true",
        "text_encoder": DEFAULT_TEXT,
        "video_vae": DEFAULT_VIDEO_VAE,
        "audio_vae": DEFAULT_AUDIO_VAE,
        "describer": DEFAULT_DESCRIBER,
        "acceleration": "none",
    }
    (job / "request.json").write_text(json.dumps({
        "video": str(video_path), "character": str(character_path), **payload,
    }, indent=2), encoding="utf-8")
    if mode == "face":
        payload["style"] = "photo"
        template = OPENJUTSU / "workflows/face.api.json"
        original = template.read_bytes()
        graph = json.loads(original)
        for node in graph.values():
            inputs = node["inputs"]
            title = node.get("_meta", {}).get("title", "")
            if node["class_type"] == "H3FaceTrackCrop":
                inputs.update(canvas_width=768, canvas_height=768, crop_factor=1.9)
                if title == "Track + crop the face":
                    inputs.update(confidence=0.12, select="centre_most")
            elif node["class_type"] == "H3FaceChunks":
                inputs.update(skip_faces_above=0.4, picture_text=(
                    "Exact face from the reference. Clear eyes, natural skin texture, relaxed jaw, "
                    "gently closed lips, lighting and shadows matching the scene."
                ))
            elif node["class_type"] == "H3FaceStitch":
                inputs.update(feather=16, colour_match=1.0)
        try:
            template.write_text(json.dumps(graph), encoding="utf8")
            remote = _submit(video_path, character_path, payload)
        finally:
            template.write_bytes(original)
    else:
        remote = _submit(video_path, character_path, payload)
    (job / "remote.json").write_text(json.dumps(remote, indent=2), encoding="utf-8")
    (job / "status.json").write_text(json.dumps({
        "job_id": job.name, "state": "queued", "openjutsu_id": remote.get("id") or remote.get("jobId"),
        "app": APP_URL,
    }, indent=2), encoding="utf-8")
    log.info("openjutsu job %s -> %s", job.name, remote)
    return {"job_id": job.name, "folder": str(job), "openjutsu": remote, "app": APP_URL}


def status(job_id: str | None = None) -> dict:
    if not job_id:
        latest = max(JOBS.glob("*/status.json"), key=lambda p: p.stat().st_mtime, default=None)
        if not latest:
            return {"state": "idle"}
        job_id = latest.parent.name
    path = JOBS / job_id / "status.json"
    if not path.is_file():
        raise FileNotFoundError(job_id)
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("kind") == "bits" and data.get("state") not in {"complete", "failed", "cancelled"}:
        return data
    remote_id = data.get("openjutsu_id")
    if remote_id and data.get("state") not in {"complete", "failed", "cancelled"}:
        try:
            remote = _get_json(f"{APP_URL}/api/jobs/{remote_id}")
            data["remote"] = remote
            state = (remote.get("status") or remote.get("state") or "").lower()
            if state in {"completed", "complete", "success", "done", "succeeded"}:
                video = remote.get("video") or {}
                url = video.get("url")
                if url and not data.get("output"):
                    out = JOBS / job_id / (video.get("name") or "openjutsu_result.mp4")
                    history = _get_json(f"{COMFY_URL}/history/{remote_id}").get(remote_id, {})
                    output_root = (NOISE / "output").resolve()
                    local = None
                    for node in history.get("outputs", {}).values():
                        for items in node.values():
                            for item in items if isinstance(items, list) else ():
                                if isinstance(item, dict) and item.get("type") == "output" and item.get("filename") == out.name:
                                    candidate = (output_root / item.get("subfolder", "") / out.name).resolve()
                                    if candidate.is_relative_to(output_root) and candidate.is_file():
                                        local = candidate
                    if local:
                        shutil.copy2(local, out)
                    else:
                        _download(APP_URL + url if url.startswith("/") else url, out)
                    data["output"] = str(out)
                if not data.get("output"):
                    raise RuntimeError("Missing result URL")
                data["state"] = "complete"
            elif state in {"failed", "error", "canceled", "cancelled"}:
                data["state"] = "failed"
                data["error"] = remote.get("error") or remote.get("message") or state
            elif state:
                now = time.time()
                started_at = float(data.get("generating_since") or now)
                data["generating_since"] = started_at
                data["queue_position"] = remote.get("queuePosition")
                if now - started_at > BIT_STALL_TIMEOUT:
                    data["state"] = "failed"
                    data["error"] = (
                        f"OpenJutsu job stalled for >{BIT_STALL_TIMEOUT // 60} min "
                        "(likely out of VRAM while loading MiniMaxH3TEModel; close Ollama/other GPU apps and retry)."
                    )
                else:
                    data["state"] = "generating"
            path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception as error:
            data["poll_error"] = str(error)
            data["poll_failures"] = data.get("poll_failures", 0) + 1
            if data["poll_failures"] >= 4:
                data.update(state="failed", error=f"Check remote job {remote_id}: {error}")
            path.write_text(json.dumps(data), encoding="utf8")
    return data


def _download(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=300) as response, dest.open("wb") as handle:
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            handle.write(chunk)


def _wait_job(job_id: str, timeout: float = 3600) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        info = status(job_id)
        if info.get("state") in {"complete", "failed", "cancelled"}:
            return info
        time.sleep(15)
    info = status(job_id)
    info.setdefault("state", "generating")
    info["error"] = info.get("error") or "Timed out waiting for this bit"
    return info


def _ffmpeg_cut(src: Path, dest: Path, start: float, length: float) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{start:.3f}", "-i", str(src), "-t", f"{length:.3f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(dest),
    ]
    subprocess.run(cmd, check=True)


def _probe_duration(path: Path) -> float:
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
        text=True,
    ).strip()
    return float(out)


def _ffmpeg_merge_bits(
    parts: list[Path],
    dest: Path,
    audio_from: Path | None = None,
    audio_start: float = 0,
    audio_length: float = 0,
    lengths=None,
    vertical: bool = False,
) -> None:
    if not parts or not audio_from:
        raise ValueError("Missing picture or soundtrack")
    lengths = lengths or [_probe_duration(x) for x in parts]
    cmd = ["ffmpeg","-nostdin","-y","-v","error"]
    filters = []
    for i, (part, seconds) in enumerate(zip(parts,lengths,strict=True)):
        if abs(_probe_duration(part)-seconds) > .55:
            raise ValueError(f"Segment {i} duration mismatch")
        cmd += ["-i",str(part)]
        filters.append(f"[{i}:v]setpts=PTS-STARTPTS,fps=30,tpad=stop_mode=clone:stop_duration=0.6,trim=duration={seconds},setsar=1[v{i}]")
    concat_inputs = "".join(f"[v{i}]" for i in range(len(parts)))
    concat = f"{concat_inputs}concat=n={len(parts)}:v=1:a=0"
    if vertical:
        concat += ",scale=720:1280:force_original_aspect_ratio=increase:force_divisible_by=2,crop=720:1280,setsar=1"
    filters.append(concat + "[out]")
    temp = dest.with_suffix(".partial.mp4")
    cmd += ["-ss",str(audio_start),"-i",str(audio_from),"-filter_complex",";".join(filters),
            "-map","[out]","-map",f"{len(parts)}:a:0","-t",str(audio_length or sum(lengths)),
            "-c:v","libx264","-crf","16","-pix_fmt","yuv420p","-c:a","aac","-b:a","192k","-movflags","+faststart",str(temp)]
    subprocess.run(cmd,check=True,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    streams=json.loads(subprocess.check_output(["ffprobe","-v","error","-show_entries","stream=duration","-of","json",str(temp)]))["streams"]
    if len(streams)!=2 or any(abs(float(x["duration"])-sum(lengths))>.1 for x in streams):
        raise RuntimeError("Final audio/video duration mismatch")
    temp.replace(dest)


def _ensure_proxy() -> None:
    # Proxy root often 404s; anything answering on 8189 means it is already up.
    if _http_alive(PROXY_URL + "/") or _up(PROXY_URL + "/system_stats"):
        return
    import net_policy

    if not PROXY_PY.is_file():
        if net_policy.offline():
            raise RuntimeError(net_policy.refuse("installing the video proxy"))
        subprocess.run(["python", "-m", "venv", str(OPENJUTSU / ".venv-proxy")], cwd=OPENJUTSU, check=True)
        subprocess.run([str(PROXY_PY), "-m", "pip", "install", "comfy-api-proxy==0.1.6"], cwd=OPENJUTSU, check=True)
        subprocess.run([str(PROXY_PY), "patch_proxy.py"], cwd=OPENJUTSU, check=True)
    env = os.environ.copy()
    env["COMFYUI_URL"] = COMFY_URL
    _spawn([str(OPENJUTSU / ".venv-proxy/Scripts/comfy-api-proxy.exe"), "run", "--max-upload-mb", "500"],
           OPENJUTSU, "openjutsu-proxy.log", env)
    deadline = time.time() + 60
    while time.time() < deadline:
        if _http_alive(PROXY_URL + "/"):
            return
        time.sleep(2)
    raise RuntimeError(f"Openjutsu proxy did not come up at {PROXY_URL}/")


def _ensure_app() -> None:
    env_path = OPENJUTSU / ".env.local"
    if not env_path.is_file():
        env_path.write_text(
            "COMFY_BASE_URL=http://127.0.0.1:8189\nCOMFY_API_KEY=\nCOMFYUI_URL=http://127.0.0.1:8188\nOPENJUTSU_PASSWORD=\n",
            encoding="utf-8",
        )
    import net_policy

    if not (OPENJUTSU / "node_modules").is_dir():
        if net_policy.offline():
            raise RuntimeError(net_policy.refuse("installing the video app"))
        subprocess.run(["npm", "ci"], cwd=OPENJUTSU, check=True, shell=True)
    if not (OPENJUTSU / ".next").is_dir():
        subprocess.run(["npm", "run", "build"], cwd=OPENJUTSU, check=True, shell=True)
    if _up(APP_URL + "/"):
        return
    _spawn(["npm", "start"], OPENJUTSU, "openjutsu-app.log", shell=True)
    _wait(APP_URL + "/", 90, "Openjutsu app")


def _submit(video: Path, character: Path, fields: dict) -> dict:
    # Prefer the Openjutsu app API so workflows stay pruned the way the UI does.
    boundary = f"----buddy{int(time.time())}"
    body = bytearray()
    for key, value in fields.items():
        body.extend(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode())
    for field, path, mime in (
        ("video", video, "video/mp4"),
        ("picture", character, "image/jpeg" if character.suffix.lower() in {".jpg", ".jpeg"} else "image/png"),
    ):
        body.extend(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"{path.name}\"\r\n"
            f"Content-Type: {mime}\r\n\r\n".encode()
        )
        body.extend(path.read_bytes())
        body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode())
    request = urllib.request.Request(
        APP_URL + "/api/jobs",
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")[:800]
        raise RuntimeError(f"Openjutsu rejected the job ({error.code}): {detail}") from error


def _spawn(command, cwd: Path, log_name: str, env=None, shell: bool = False) -> None:
    log_path = OPENJUTSU / "logs" if OPENJUTSU.is_dir() else ROOT / "data"
    log_path.mkdir(parents=True, exist_ok=True)
    handle = (log_path / log_name).open("ab")
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(command, cwd=cwd, stdout=handle, stderr=handle, env=env, shell=shell, creationflags=flags)


def _wait(url: str, seconds: float, label: str) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if _up(url):
            return
        time.sleep(2)
    raise RuntimeError(f"{label} did not come up at {url}")


def _up(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return 200 <= response.status < 500
    except Exception:
        return False


def _http_alive(url: str) -> bool:
    """True if anything answers, including 404 (comfy-api-proxy root does that)."""
    try:
        urllib.request.urlopen(url, timeout=3)
        return True
    except urllib.error.HTTPError:
        return True
    except Exception:
        return False


def _get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=60) as response:
        return json.loads(response.read().decode())


if __name__ == "__main__":
    if sys.argv[1:2] == ["--monitor"]:
        monitor(sys.argv[2])
    else:
        print(json.dumps(doctor(), indent=2))
