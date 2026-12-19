"""Download the pinned Wan Animate, vision, VAE, acceleration, and pose weights."""
import hashlib
from pathlib import Path
import shutil
import sys
import time
from install_wan import ROOT, install

MODELS = [
    ("vae", "Comfy-Org/Wan-2.2", "5df3a4a3ed0628002308022198249dbbbd045d09",
     "split_files/vae/wan_2.1_vae.safetensors", 253815318,
     "2fc39d31359a4b0a64f55876d8ff7fa8d780956ae2cb13463b0223e15148976b"),
    ("loras", "Kijai/WanVideo_comfy", "8260d429d19fd7a72304cad059160b95d843913f",
     "Lightx2v/lightx2v_I2V_14B_480p_cfg_step_distill_rank64_bf16.safetensors", 738005744,
     "85c4a61c30e0497aa44b91d93a893b624708461a56fe5485183b28fa07e2dfb3"),
    ("clip_vision", "Comfy-Org/Wan_2.1_ComfyUI_repackaged", "d6258323e18f14c60d37899da97ca555f3118259",
     "split_files/clip_vision/clip_vision_h.safetensors", 1264219396,
     "64a7ef761bfccbadbaa3da77366aac4185a6c58fa5de5f589b42a65bcc21f161"),
    ("checkpoints", "Comfy-Org/SDPose", "acb43fbe8142b54d9ebd52b720b81dd4e14c8d81",
     "checkpoints/sdpose_wholebody_fp16.safetensors", 1916645792,
     "63d01f9a7494560693b24767f4469d59c9d3266b31ff0a253e74d1e611442721"),
    ("diffusion_models", "Kijai/WanVideo_comfy_fp8_scaled", "033a4e487f60220b3d6e469599a6aebc46e13cee",
     "Wan22Animate/Wan2_2-Animate-14B_fp8_e4m3fn_scaled_KJ.safetensors", 18401760586,
     "2936b31473a967e7a429a6646bba60e7862d0938e178b58b2a140f391dd5b8e6"),
]

RELIGHT = ("loras", "Kijai/WanVideo_comfy", "8260d429d19fd7a72304cad059160b95d843913f",
           "LoRAs/Wan22_relight/WanAnimate_relight_lora_fp16.safetensors", 1436672440,
           "fc646c74c73f4b251f5fd9bc440ef21b03b27305f499966c68b2b3aa31498561")


def install_xet(model):
    """Use the model host's Xet transport and verify the completed model."""
    from huggingface_hub import hf_hub_download

    folder, repo, revision, source, _, checksum = model
    target = ROOT / folder / source.rsplit("/", 1)[-1]
    if target.exists():
        return
    print(f"Downloading {target.name} with Xet", flush=True)
    cached = Path(hf_hub_download(repo, source, revision=revision))
    with cached.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != checksum:
            raise ValueError(f"Checksum mismatch for {target.name}")
    if not target.exists():
        temporary = target.with_suffix(".xet-ready")
        shutil.copyfile(cached, temporary)
        temporary.replace(target)
    print(f"Verified {target}", flush=True)


if __name__ == "__main__":
    if "--main-xet" in sys.argv:
        install_xet(MODELS[-1])
        sys.exit()
    if "--mix-xet" in sys.argv:
        for model in (MODELS[-2], RELIGHT):
            install_xet(model)
        sys.exit()
    selected = [RELIGHT] if "--relight-only" in sys.argv else [*MODELS, RELIGHT]
    for folder, repo, revision, source, size, checksum in selected:
        name = source.rsplit("/", 1)[-1]
        for attempt in range(3):
            try:
                install(f"{folder}/{name}", size, checksum, f"https://huggingface.co/{repo}/resolve/{revision}/{source}")
                break
            except Exception as error:
                if attempt == 2:
                    raise
                print(f"Retrying {name}: {error}", flush=True)
                time.sleep(10)
    print("All Wan Animate model checksums verified.", flush=True)
