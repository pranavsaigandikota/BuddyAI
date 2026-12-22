"""Prepare a local reference clip for the F5 voice engine."""
import shutil
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

import numpy as np
import soundfile as sf

from config import DATA_DIR


def import_voice(source, transcribe):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise ValueError("Install FFmpeg to import audio clips.")
    source = Path(source).resolve(strict=True)
    if not source.is_file() or source.stat().st_size > 100_000_000:
        raise ValueError("Choose a local audio file under 100 MB.")
    root = DATA_DIR / "voice_clips"
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as directory:
        scratch = Path(directory)
        wav = scratch / "reference.wav"
        result = subprocess.run(
            [ffmpeg, "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file,pipe", "-i", str(source),
             "-map", "0:a:0", "-t", "12", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)],
            capture_output=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode:
            raise ValueError("Buddy couldn’t decode an audio track in this file.")
        audio, rate = sf.read(wav, dtype="float32")
        if audio.size < 3 * rate or float(np.sqrt(np.mean(audio ** 2))) < 0.002:
            raise ValueError("Choose a clip with at least three seconds of clear speech.")
        transcript = transcribe(audio).strip()
        if not transcript:
            raise ValueError("Buddy couldn’t find clear speech in this clip.")
        name = f"imported-{uuid4().hex[:12]}"
        profile = root / name
        profile.mkdir()
        try:
            (profile / "reference.txt").write_text(transcript, encoding="utf-8")
            wav.replace(profile / "reference.wav")
        except Exception:
            shutil.rmtree(profile)
            raise
    return name
