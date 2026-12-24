"""Media for the phone channel: local authenticated URLs + optional Google Drive share.

Primary path: store under ``data/phone_media/`` and serve via the phone chat API
(works over Tailscale without cloud). Drive upload is optional and only runs when
the agent Brave profile is signed into Google Drive — otherwise callers get a clear
blocked message (no second OAuth invented here).
"""
from __future__ import annotations

import base64
import logging
import secrets
import time
from pathlib import Path

from config import DATA_DIR

log = logging.getLogger("jarvis.phone_share")

MEDIA_DIR = DATA_DIR / "phone_media"
UPLOAD_DIR = DATA_DIR / "phone_uploads"
for _d in (MEDIA_DIR, UPLOAD_DIR):
    _d.mkdir(exist_ok=True)

# Base64 JPEGs waiting to be attached to the next Brain turn (phone → Buddy).
_pending_images: list[str] = []


def add_pending_images(images: list[str]) -> None:
    """Show these base64 pictures to the model with the next request. Used by the desktop chat too."""
    _pending_images.extend(images)


def take_pending_images() -> list[str]:
    """Drain phone-attached images for the next brain turn (base64 JPEG)."""
    out = list(_pending_images)
    _pending_images.clear()
    return out


def queue_image_b64(b64: str) -> None:
    if b64:
        _pending_images.append(b64)


def _safe_name(name: str) -> str:
    base = Path(name or "file").name
    keep = "".join(c if c.isalnum() or c in "._- " else "_" for c in base).strip() or "file"
    return keep[:120]


def store_bytes(data: bytes, filename: str = "file.bin", *, inbound: bool = False) -> dict:
    """Write bytes into phone media/uploads; return id + relative path info."""
    folder = UPLOAD_DIR if inbound else MEDIA_DIR
    stamp = time.strftime("%Y%m%d_%H%M%S")
    token = secrets.token_hex(4)
    name = f"{stamp}_{token}_{_safe_name(filename)}"
    path = folder / name
    path.write_bytes(data)
    rel = f"{'uploads' if inbound else 'media'}/{name}"
    return {
        "id": name,
        "path": str(path),
        "rel": rel,
        "bytes": len(data),
        "filename": _safe_name(filename),
        "mime_guess": _mime(name),
    }


def store_file(path: str | Path, *, copy: bool = True) -> dict:
    src = Path(path)
    data = src.read_bytes()
    return store_bytes(data, src.name, inbound=False)


def store_b64(b64: str, filename: str = "image.jpg") -> dict:
    return store_bytes(base64.b64decode(b64), filename, inbound=False)


def resolve_media(rel_or_id: str) -> Path | None:
    """Resolve a media id or rel path under phone_media / phone_uploads."""
    name = Path(rel_or_id).name
    for folder in (MEDIA_DIR, UPLOAD_DIR):
        p = folder / name
        if p.is_file():
            return p
    # allow media/<name> style
    cand = DATA_DIR / "phone_media" / name
    if cand.is_file():
        return cand
    cand = DATA_DIR / "phone_uploads" / name
    return cand if cand.is_file() else None


def _mime(name: str) -> str:
    ext = Path(name).suffix.lower()
    return {
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".gif": "image/gif", ".webp": "image/webp", ".pdf": "application/pdf",
        ".txt": "text/plain", ".md": "text/markdown", ".json": "application/json",
        ".mp4": "video/mp4", ".wav": "audio/wav",
    }.get(ext, "application/octet-stream")


def drive_status() -> dict:
    """Report whether Drive sharing is available without inventing OAuth."""
    profile = DATA_DIR / "browser"
    cookies = profile / "Default" / "Network" / "Cookies"
    signed_hint = cookies.exists() and cookies.stat().st_size > 0
    sync_roots = [
        Path.home() / "Google Drive",
        Path.home() / "My Drive",
        Path(r"G:\My Drive"),
        Path.home() / "Documents" / "My Drive",
    ]
    sync = next((str(p) for p in sync_roots if p.is_dir()), None)
    return {
        "agent_profile": str(profile),
        "agent_profile_has_cookies": signed_hint,
        "drive_sync_folder": sync,
        "api_credentials": (DATA_DIR / "gdrive_token.json").exists(),
        "ready": bool(sync) or (DATA_DIR / "gdrive_token.json").exists(),
        "message": (
            "Drive upload ready via sync folder or gdrive_token.json."
            if (sync or (DATA_DIR / "gdrive_token.json").exists())
            else (
                "Drive upload not configured. Sign into Google Drive in the agent browser "
                "(tray → Show agent browser) OR install Google Drive for desktop so a sync folder exists, "
                "OR place OAuth token at data/gdrive_token.json. Until then, files are shared as Tailscale "
                "chat media links only (safe, private to your tailnet)."
            )
        ),
    }


def share_file(path: str | Path, *, prefer_drive: bool = True) -> dict:
    """Share a file with the user: always store for phone chat; optionally Drive.

    Returns ``{local, drive?, blocked?}``. Never emails anyone.
    """
    local = store_file(path)
    result: dict = {"local": local, "drive": None, "blocked": None}
    if not prefer_drive:
        return result
    st = drive_status()
    if st.get("drive_sync_folder"):
        try:
            dest_dir = Path(st["drive_sync_folder"]) / "JARVIS_phone_share"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / local["filename"]
            dest.write_bytes(Path(local["path"]).read_bytes())
            result["drive"] = {
                "method": "sync_folder",
                "path": str(dest),
                "note": "File copied into Google Drive sync. Open Drive on your phone; "
                        "link-sharing via API is not set up — use the phone-chat media URL for a direct link.",
            }
            return result
        except Exception as e:
            log.warning("Drive sync copy failed: %s", e)
            result["blocked"] = f"Drive sync copy failed: {e}"
            return result
    if st.get("api_credentials"):
        result["blocked"] = (
            "data/gdrive_token.json present but Drive API client is not wired yet; "
            "use the phone-chat media URL, or use the Google Drive sync folder."
        )
        return result
    result["blocked"] = st["message"]
    return result
