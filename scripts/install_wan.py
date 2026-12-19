"""Download and verify the official Wan 2.2 5B files in resumable ranges."""
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess

ROOT = Path(os.environ["LOCALAPPDATA"]) / "Comfy-Desktop/ComfyUI-Shared/models"
BASE = "https://huggingface.co/Comfy-Org/Wan-2.2/resolve/5df3a4a3ed0628002308022198249dbbbd045d09/split_files/"
FILES = {
    "diffusion_models/wan2.2_ti2v_5B_fp16.safetensors": (
        9999658848, "456f901338bd9eadbded3828b819109a9b68e8a525ca5cf8d0049a69fcfeca1e"),
    "text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors": (
        6735906897, "c3355d30191f1f066b26d93fba017ae9809dce6c627dda5f6a66eaa651204f68"),
    "vae/wan2.2_vae.safetensors": (
        1409400960, "e40321bd36b9709991dae2530eb4ac303dd168276980d3e9bc4b6e2b75fed156"),
}
CHUNK = 64 * 1024 ** 2


def install(name, size, digest, url=None):
    target = ROOT / name
    if target.is_file():
        with target.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() == digest:
                return
        raise ValueError(f"Unexpected checksum for existing {target}")
    parts = target.with_suffix(".ranges")
    parts.mkdir(parents=True, exist_ok=True)

    def fetch(start):
        end = min(start + CHUNK, size) - 1
        part = parts / str(start)
        length = end - start + 1
        if part.exists() and part.stat().st_size == length:
            return part
        result = subprocess.run([
            "curl.exe", "-fLsS", "--retry", "3", "--max-time", "300", "--range",
            f"{start}-{end}", "-w", "%{http_code}", "-o", str(part), url or BASE + name,
        ], check=True, capture_output=True, text=True)
        if result.stdout != "206" or part.stat().st_size != length:
            part.unlink(missing_ok=True)
            raise ValueError(f"Unexpected range response for {name} at {start}")
        return part

    staged = target.with_suffix(".joining")
    checksum = hashlib.sha256()
    with ThreadPoolExecutor(max_workers=8) as pool, staged.open("wb") as output:
        for index, part in enumerate(pool.map(fetch, range(0, size, CHUNK)), 1):
            with part.open("rb") as source:
                while block := source.read(1024 ** 2):
                    output.write(block)
                    checksum.update(block)
            if index % 8 == 0 or output.tell() == size:
                print(f"{name}: {output.tell() / size:.0%}", flush=True)
    if checksum.hexdigest() != digest:
        raise ValueError(f"Checksum mismatch for {name}")
    staged.replace(target)
    for part in parts.iterdir():
        part.unlink()
    parts.rmdir()
    print(f"Verified {target}", flush=True)


if __name__ == "__main__":
    for model, (size, digest) in FILES.items():
        install(model, size, digest)
