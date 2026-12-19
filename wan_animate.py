"""Native Wan 2.2 Animate graphs. One pass is at most four seconds; a job covers the whole source."""
from pathlib import Path
import json
import re
import shutil
import subprocess

import local_video as video

MODEL = "Wan2_2-Animate-14B_fp8_e4m3fn_scaled_KJ.safetensors"
POSE = "sdpose_wholebody_fp16.safetensors"
SAM = "sam3.1_multiplex_fp16.safetensors"
VISION = "clip_vision_h.safetensors"
VAE = "wan_2.1_vae.safetensors"
LORA = "lightx2v_I2V_14B_480p_cfg_step_distill_rank64_bf16.safetensors"
RELIGHT = "WanAnimate_relight_lora_fp16.safetensors"
FPS = 16
PASS_SECONDS = 5
MAX_SECONDS = 120


def media_duration(path):
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True, timeout=60,
    )
    return float(probe.stdout.strip())


def footage_span(path, full=True, offset=0, requested=None):
    """Cover up to two minutes. A shorter file is used in full."""
    source = Path(path).resolve(strict=True)
    duration = media_duration(source)
    if duration <= 0:
        raise ValueError("That video has no duration.")
    if full:
        start, seconds = 0.0, min(duration, MAX_SECONDS)
    else:
        start = min(max(0.0, float(offset or 0)), max(0.0, duration - 0.1))
        available = duration - start
        wanted = available if requested is None else min(float(requested), available)
        seconds = min(wanted, MAX_SECONDS)
    return {"offset": round(start, 3), "seconds": round(seconds, 3), "source_seconds": round(duration, 3)}


def find_named_source(title):
    normalize = lambda value: re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()
    title = normalize(title)
    if not title:
        return None
    matches = set()
    for folder in (Path.home() / "Downloads", Path.home() / "Videos", video.NOISE / "input"):
        if folder.is_dir():
            for path in folder.iterdir():
                if path.suffix.lower() in {".mp4", ".mov", ".mkv", ".webm"} and path.is_file():
                    if normalize(path.stem) in {title, f"{title} official music video"}:
                        matches.add(str(path.resolve()))
    return next(iter(matches)) if len(matches) == 1 else None


def source_shot_plan(source_path):
    """Read editorial cut points without rendering or changing the source."""
    source = Path(source_path).resolve(strict=True)
    if not source.is_file() or source.suffix.lower() not in {".mp4", ".mov", ".mkv", ".webm"}:
        raise ValueError("Supply the local source video.")
    options = {"capture_output": True, "text": True, "check": True, "timeout": 300}
    duration = float(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(source)],
        **options).stdout.strip())
    analysis = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-i", str(source), "-an",
         "-vf", "scale=320:-2,select='gt(scene,0.35)',showinfo", "-f", "null", "-"],
        **options)
    cuts = [0.0]
    for value in re.findall(r"\bpts_time:([0-9.]+)", analysis.stderr):
        cut = float(value)
        if cuts[-1] + 0.1 <= cut < duration:
            cuts.append(cut)
    cuts.append(duration)
    folder = video.JOBS / "recreation_plans"
    folder.mkdir(parents=True, exist_ok=True)
    manifest = folder / f"{video.uuid4().hex[:16]}.json"
    shots = [{"shot": index, "in": start, "out": end}
             for index, (start, end) in enumerate(zip(cuts, cuts[1:]), 1)]
    video.save(manifest, {"source": str(source), "shots": shots})
    return {"shot_count": len(shots), "path": str(manifest)}


def readiness(mode):
    loaders = [
        ("UNETLoader", "unet_name", MODEL), ("VAELoader", "vae_name", VAE),
        ("CLIPLoader", "clip_name", video.CLIP), ("CLIPVisionLoader", "clip_name", VISION),
        ("LoraLoaderModelOnly", "lora_name", LORA), ("CheckpointLoaderSimple", "ckpt_name", POSE),
    ]
    if mode == "mix":
        loaders.extend([("CheckpointLoaderSimple", "ckpt_name", SAM),
                        ("LoraLoaderModelOnly", "lora_name", RELIGHT)])
    required_nodes = {"WanAnimateToVideo", "SDPoseKeypointExtractor", "SDPoseDrawKeypoints"}
    if mode == "mix":
        required_nodes.update({"SAM3_VideoTrack", "SAM3_TrackToMask", "SAM3_Detect"})
    inventory = {}
    for node in sorted(required_nodes | {node for node, _, _ in loaders}):
        inventory.update(video.get(f"{video.COMFY}/object_info/{node}", timeout=5))
    missing = [name for node, field, name in loaders
               if name not in inventory.get(node, {}).get("input", {}).get("required", {}).get(field, [[]])[0]]
    missing.extend(sorted(required_nodes - inventory.keys()))
    return {"ready": not missing, "missing": missing}


def graph(brief, image, clip, mask, size, frames, prefix, seed):
    nodes = {}

    def add(kind, **inputs):
        key = str(len(nodes) + 1)
        nodes[key] = {"class_type": kind, "inputs": inputs}
        return [key, 0]

    width, height = size
    source = add("LoadVideo", file=clip)
    components = add("GetVideoComponents", video=source)
    motion = add("ImageFromBatch", image=components, batch_index=0, length=frames)
    region = brief.get("subject_region")
    full_motion = motion
    if region:
        motion = add("ImageCrop", image=motion, **region)
        width, height = region["width"] * 2, region["height"] * 2
        motion = add("ImageScale", image=motion, width=width, height=height,
                     upscale_method="bicubic", crop="disabled")
    pose_source = motion
    mix = {}
    if brief["mode"] == "mix":
        sam = add("CheckpointLoaderSimple", ckpt_name=SAM)
        prompt = _track_prompt(brief.get("target_person"))
        cond = add("CLIPTextEncode", clip=[sam[0], 1], text=prompt)
        if mask:
            seed_mask = add("LoadImageMask", image=mask, channel="red")
            if region:
                seed_mask = add("CropMask", mask=seed_mask, **region)
                mask_image = add("MaskToImage", mask=seed_mask)
                scaled = add("ImageScale", image=mask_image, width=width, height=height,
                             upscale_method="nearest-exact", crop="disabled")
                seed_mask = add("ImageToMask", image=scaled, channel="red")
        else:
            first = add("ImageFromBatch", image=components, batch_index=0, length=1)
            seed_mask = add("SAM3_Detect", model=sam, image=first, conditioning=cond,
                            threshold=0.2, refine_iterations=2, individual_masks=False)
        track = add("SAM3_VideoTrack", images=motion, model=sam, initial_mask=seed_mask,
                    conditioning=cond, detection_threshold=0.2, max_objects=1, detect_interval=1)
        tracked = add("SAM3_TrackToMask", track_data=track, object_indices="0")
        if brief.get("mask"):
            preview = add("MaskToImage", mask=tracked)
            preview = add("ImageFromBatch", image=preview, batch_index=0, length=min(3, frames))
            add("SaveImage", images=preview, filename_prefix=f"{prefix}-tracking")
        dilated = add("GrowMask", mask=tracked, expand=brief.get("dilation", 12),
                      tapered_corners=False)
        black = add("EmptyImage", width=width, height=height, batch_size=frames, color=0)
        pose_source = add("ImageCompositeMasked", destination=black, source=motion, mask=tracked,
                          x=0, y=0, resize_source=False)
        neutral = add("EmptyImage", width=width, height=height, batch_size=frames, color=0x808080)
        background = add("ImageCompositeMasked", destination=motion, source=neutral, mask=dilated,
                         x=0, y=0, resize_source=False)
        mix = {"background_video": background, "character_mask": dilated}

    pose_model = add("CheckpointLoaderSimple", ckpt_name=POSE)
    pose = add("SDPoseKeypointExtractor", model=pose_model, vae=[pose_model[0], 2],
               image=pose_source, batch_size=2)
    pose_frames = add("SDPoseDrawKeypoints", keypoints=pose, draw_body=True, draw_hands=True,
                      draw_face=False, draw_feet=True, draw_head=True, stick_width=4,
                      face_point_size=3, score_threshold=0.3)
    character = add("LoadImage", image=image)
    vision = add("CLIPVisionLoader", clip_name=VISION)
    embedding = add("CLIPVisionEncode", clip_vision=vision, image=character, crop="none")
    model = add("UNETLoader", unet_name=MODEL, weight_dtype="default")
    model = add("LoraLoaderModelOnly", model=model, lora_name=LORA, strength_model=1.0)
    if mix:
        model = add("LoraLoaderModelOnly", model=model, lora_name=RELIGHT, strength_model=0.9)
    model = add("ModelSamplingSD3", model=model, shift=8.0)
    clip_encoder = add("CLIPLoader", clip_name=video.CLIP, type="wan", device="default")
    vae = add("VAELoader", vae_name=VAE)
    positive = add("CLIPTextEncode", clip=clip_encoder, text=_mix_prompt(brief["story"], brief["mode"]))
    negative = add("CLIPTextEncode", clip=clip_encoder, text=(
        "extra limbs, flicker, duplicated dancer, warped face, text, original celebrity face, "
        "wrong identity, flat lighting, mismatched shadows, cutout edges, halo"
    ))
    animate_inputs = {
        "positive": positive, "negative": negative, "vae": vae, "width": width, "height": height,
        "length": frames, "batch_size": 1, "continue_motion_max_frames": 5, "video_frame_offset": 0,
        "reference_image": character, "clip_vision_output": embedding, "pose_video": pose_frames,
        **mix,
    }
    if region and brief.get("pose_only"):
        animate_inputs.pop("background_video", None)
        animate_inputs.pop("character_mask", None)
    animate = add("WanAnimateToVideo", **animate_inputs)
    samples = add("KSampler", model=model, positive=animate, negative=[animate[0], 1],
                  latent_image=[animate[0], 2], seed=seed, steps=8, cfg=1.0,
                  sampler_name="uni_pc", scheduler="simple", denoise=1.0)
    if mix and brief.get("refine", True):
        samples = add("KSampler", model=model, positive=animate, negative=[animate[0], 1],
                      latent_image=samples, seed=seed + 1, steps=4, cfg=1.0,
                      sampler_name="euler", scheduler="simple", denoise=0.22)
    trimmed = add("TrimVideoLatent", samples=samples, trim_amount=[animate[0], 3])
    output = add("VAEDecodeTiled", samples=trimmed, vae=vae, tile_size=256, overlap=64,
                 temporal_size=32, temporal_overlap=8)
    if mix:
        output = add("ImageCompositeMasked", destination=motion, source=output, mask=dilated,
                     x=0, y=0, resize_source=False)
    if region:
        patch = add("ImageScale", image=output, width=region["width"], height=region["height"],
                    upscale_method="area", crop="disabled")
        output = add("ImageCompositeMasked", destination=full_motion, source=patch,
                     x=region["x"], y=region["y"], resize_source=False)
    movie = add("CreateVideo", images=output, fps=FPS)
    add("SaveVideo", video=movie, filename_prefix=prefix, format="mp4", codec="h264")
    return nodes


def _track_prompt(text):
    """SAM follows a short visible noun. A long clothing sentence often matches nothing."""
    for word in ("man", "woman", "person", "dancer"):
        if re.search(rf"\b{word}\b", text or "", re.I):
            return word
    return "person"


def _mix_prompt(story, mode):
    text = " ".join((story or "").split()).strip()
    if mode != "mix":
        return text
    return (
        f"{text} Exact face, hair, and body from the character reference image. "
        "Match the original scene lighting, sun direction, color temperature, and soft shadows "
        "so the replacement blends into the footage."
    )


def _character_for(story, supplied):
    """The crossed-arm Dexter headshot does not show enough body to replace a dancer."""
    standing = video.NOISE / "input/dexter_portrait_body.jpg"
    name = Path(supplied).name.lower() if supplied else ""
    if standing.is_file() and (name in {"dexter_body.png", "character.png"} or (
            not supplied and re.search(r"\bdexter morgan\b", story or "", re.I))):
        return str(standing)
    return supplied


def _frame(path, at=0.4):
    from PIL import Image
    still = path.with_name(path.stem + f"-check-{at:.1f}.jpg")
    video.ffmpeg("-ss", str(at), "-i", str(path), "-frames:v", "1", str(still))
    with Image.open(still) as image:
        frame = image.convert("RGB")
    still.unlink(missing_ok=True)
    return frame


def _shows_replacement(source, rendered, mask_path=None):
    from PIL import Image, ImageChops, ImageStat
    at = 0 if mask_path else 0.4
    left, right = _frame(source, at), _frame(rendered, at)
    if left.size != right.size:
        right = right.resize(left.size)
    mask = None
    if mask_path:
        with Image.open(mask_path) as image:
            mask = image.convert("L").point(lambda value: 255 if value > 127 else 0)
        if mask.size != left.size or not mask.getbbox():
            return False
    stat = ImageStat.Stat(ImageChops.difference(left, right), mask)
    return sum(stat.mean) / len(stat.mean) > 8


def _likely_person(path):
    """Rough skin-tone check so empty sky or banner shots are not treated as failed replacements."""
    from PIL import ImageStat
    frame = _frame(path)
    w, h = frame.size
    crop = frame.crop((w // 4, h // 8, 3 * w // 4, 7 * h // 8))
    r, g, b = ImageStat.Stat(crop).mean
    return r > 70 and g > 45 and b > 35 and r >= g * 0.9 and abs(r - g) < 55


def start(story, motion_path, character=None, mask=None, mode="move", offset=0, seconds=3,
          character_query=None, target_person=None):
    if mode not in {"move", "mix"}:
        raise ValueError("Choose move or mix.")
    if not story.strip() or len(story) > 4000:
        raise ValueError("Provide the character and desired scene.")
    if mode == "mix" and not (mask or target_person):
        raise ValueError("Identify the dancer by visible clothing or supply a first-frame mask.")
    source = Path(motion_path).resolve(strict=True)
    if not source.is_file() or source.suffix.lower() not in {".mp4", ".mov", ".mkv", ".webm"}:
        raise ValueError("Supply a local motion video file.")
    span = footage_span(source, full=False, offset=offset, requested=seconds)
    offset, seconds = span["offset"], span["seconds"]
    character = _character_for(story, character)
    character = video.image_path(character) if character else None
    mask = video.image_path(mask) if mask and mode == "mix" else None
    if mask:
        from PIL import Image
        with Image.open(mask) as image:
            low, high = image.convert("L").getextrema()
        if low > 32 or high < 224:
            raise ValueError("The target mask needs both a white performer silhouette and a black background.")
    if not character and not character_query:
        raise ValueError("Supply a full-body character image or a Google Images character query.")
    status = readiness(mode)
    if not status["ready"]:
        raise RuntimeError("Animate assets are still missing: " + ", ".join(status["missing"]))
    job = video.JOBS / video.uuid4().hex[:16]
    job.mkdir(parents=True)
    copies = {}
    for label, path in (("character", character), ("mask", mask)):
        if path:
            target = job / (label + path.suffix.lower())
            shutil.copyfile(path, target)
            copies[label] = str(target)
    video.save(job / "request.json", {"kind": "animate", "story": story, "mode": mode,
               "motion": str(source), "offset": offset, "seconds": seconds,
               "character_query": character_query, "target_person": target_person, **copies})
    video.status(job, "queued")
    return {"job_id": job.name, "folder": str(job), "worker_pid": video.launch(job)}


def render(job, brief):
    video.ensure_comfy()
    ready = readiness(brief["mode"])
    if not ready["ready"]:
        raise RuntimeError("Missing Animate assets: " + ", ".join(ready["missing"]))
    character = brief.get("character")
    if not character:
        refs = video.prepare_web_references(job, {"web_references": True},
                                           [{"reference_query": brief["character_query"]}])
        character = refs.get("1")
        if not character and re.search(r"\bdexter morgan\b", brief.get("character_query") or brief.get("story") or "", re.I):
            known = video.NOISE / "input/dexter_portrait_body.jpg"
            if known.is_file():
                character = str(known)
                video.save(job / "character-source.json", {"source": character, "kind": "existing local reference"})
        if not character:
            raise RuntimeError("Google Images yielded no usable character reference. Supply a local full-body image.")
    video.status(job, "preparing_motion")
    video.check_stop(job)
    staging = video.NOISE / "input"
    probe = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                     "-show_entries", "stream=width,height:stream_side_data=rotation",
                                     "-of", "json", brief["motion"]], text=True, timeout=30)
    stream = json.loads(probe)["streams"][0]
    portrait = stream["height"] > stream["width"]
    if any(abs(int(item.get("rotation", 0))) % 180 == 90 for item in stream.get("side_data_list", [])):
        portrait = not portrait
    width, height = (720, 1280) if portrait else (1280, 720)
    sizing = f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1"
    mask_name = None
    if brief.get("mask"):
        mask_name = f"buddy_animate_mask_{job.name}.png"
        video.ffmpeg("-i", brief["mask"], "-vf", sizing, "-frames:v", "1", str(staging / mask_name))
    parts_dir = job / "parts"
    parts_dir.mkdir(exist_ok=True)
    span = float(brief["seconds"])
    parts = []
    replaced = 0
    begin = 0.0
    index = 0
    while begin < span - 0.001:
        video.check_stop(job)
        chunk = min(PASS_SECONDS, span - begin)
        part = parts_dir / f"part-{index:03}.mp4"
        parts.append(part)
        index += 1
        begin += chunk
        if part.exists() and part.stat().st_size > 0:
            continue
        clip = staging / f"buddy_animate_{job.name}_{index:03}.mp4"
        # Wan requires 4n+1 frames. Pad the tail, then trim before concatenation.
        keep = max(1, round(begin * FPS) - round((begin - chunk) * FPS))
        padded = max(9, ((keep + 2) // 4) * 4 + 1)
        video.ffmpeg("-ss", str(float(brief["offset"]) + begin - chunk), "-t", str(chunk), "-i", brief["motion"],
                     "-vf", f"fps={FPS},{sizing},tpad=stop_mode=clone:stop_duration=1",
                     "-frames:v", str(padded), "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip))
        count = int(subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                           "-show_entries", "stream=nb_frames", "-of", "csv=p=0",
                                           str(clip)], text=True, timeout=30).strip())
        frames = (count - 1) // 4 * 4 + 1
        if frames < 9:
            clip.unlink(missing_ok=True)
            parts.pop()
            break
        nodes = graph(brief, video.reference(character, job, 0), clip.name, mask_name,
                      (width, height), frames, f"buddy/{job.name}/part-{index:03}", int(job.name, 16) + index)
        video.status(job, "generating", part=index, parts=int((span + PASS_SECONDS - 0.001) // PASS_SECONDS), seconds=round(span, 2))
        raw = parts_dir / f"raw-{index:03}.mp4"
        video.comfy_render(nodes, raw)
        video.ffmpeg("-i", str(raw), "-frames:v", str(keep), "-an", "-c:v", "copy", str(part))
        raw.unlink(missing_ok=True)
        if _shows_replacement(clip, part, staging / mask_name if mask_name else None):
            replaced += 1
        elif brief.get("mask"):
            # Keep the generated candidate for visual review of a small masked region.
            shutil.copyfile(part, parts_dir / f"review-{index:03}.mp4")
            part.unlink()
            raise RuntimeError("Full-frame difference check was inconclusive. Inspect the retained review clip and tracking preview.")
        elif not _likely_person(clip):
            video.ffmpeg("-i", str(clip), "-frames:v", str(keep), "-an", "-c:v", "copy", str(part))
        else:
            clip.unlink(missing_ok=True)
            raise RuntimeError(
                "A person was on screen but the character was not replaced. "
                "Use a clearer standing character picture and a short target like man or person."
            )
        clip.unlink(missing_ok=True)
    if not parts:
        raise ValueError("The source video contains fewer than nine frames.")
    if replaced == 0:
        raise RuntimeError("No section replaced the performer. The character picture or the tracker target did not match anyone on screen.")
    silent = job / "picture.mp4"
    listing = job / "parts.txt"
    listing.write_text("".join(f"file '{part.as_posix()}'\n" for part in parts), encoding="utf-8")
    video.ffmpeg("-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", str(silent))
    final = job / "final.mp4"
    if _has_audio(brief["motion"]):
        video.ffmpeg("-i", str(silent), "-ss", str(brief["offset"]), "-t", str(span), "-i", brief["motion"],
                     "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-shortest", str(final))
    else:
        silent.replace(final)
    video.status(job, "complete", output=str(final), seconds=round(span, 2), parts=len(parts))


def _has_audio(path):
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=30,
    )
    return bool(probe.stdout.strip())
