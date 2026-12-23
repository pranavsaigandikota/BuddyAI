"""Portable local-first data export and import (zero sign-up, zero cloud required).

Allows everyday Open/Custom/Developer users to move their chats, memories,
routines, settings, and skills to another PC in a single verifiable .zip archive.
Never exports Regulated workspace data.
"""
from __future__ import annotations

import hashlib
import json
import time
import zipfile
from pathlib import Path
from typing import Any

from config import DATA_DIR
from modes import mode_manager

EXPORTABLE_FILES = (
    "settings.json",
    "research.json",
    "features.json",
    "routines.json",
    "workspace_bots.json",
    "workspace_groups.json",
    "memory.db",
    "mode_config.json",
)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def export_user_data(dest_zip: Path, *, data_dir: Path = DATA_DIR) -> tuple[bool, str, dict[str, Any]]:
    """Bundle local user data into ``dest_zip`` with SHA-256 manifest for moving to another PC."""
    ok, reason = mode_manager.can_export_user_data()
    if not ok:
        return False, reason, {}

    dest_zip = Path(dest_zip)
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    manifest_files: dict[str, str] = {}

    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fname in EXPORTABLE_FILES:
            src = data_dir / fname
            if src.is_file():
                zf.write(src, arcname=f"data/{fname}")
                manifest_files[f"data/{fname}"] = _sha256(src)

        skills_dir = data_dir / "skills"
        if skills_dir.is_dir():
            for p in sorted(skills_dir.rglob("*")):
                if p.is_file():
                    rel = p.relative_to(data_dir).as_posix()
                    zf.write(p, arcname=f"data/{rel}")
                    manifest_files[f"data/{rel}"] = _sha256(p)

        manifest = {
            "format": "buddyai-portable-v1",
            "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "file_count": len(manifest_files),
            "files": manifest_files,
        }
        zf.writestr("manifest.json", json.dumps(manifest, indent=2))

    return True, f"Exported {len(manifest_files)} files to {dest_zip.name}.", manifest


def import_user_data(src_zip: Path, *, data_dir: Path = DATA_DIR) -> tuple[bool, str, int]:
    """Verify SHA-256 manifest and restore portable BuddyAI data onto this PC."""
    if mode_manager.mode.value == "regulated":
        return False, "Cannot import unverified external data into a Regulated workspace.", 0

    src_zip = Path(src_zip)
    if not src_zip.is_file():
        return False, f"Archive not found: {src_zip}", 0

    restored = 0
    with zipfile.ZipFile(src_zip, "r") as zf:
        if "manifest.json" not in zf.namelist():
            return False, "Invalid BuddyAI export archive (missing manifest.json).", 0
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        expected = manifest.get("files") or {}

        for arcname, expected_sha in expected.items():
            if not arcname.startswith("data/") or ".." in arcname or "workspaces/regulated" in arcname:
                return False, f"Rejected unsafe archive path: {arcname}", 0
            raw = zf.read(arcname)
            actual_sha = hashlib.sha256(raw).hexdigest()
            if actual_sha != expected_sha:
                return False, f"Integrity check failed for {arcname} (SHA-256 mismatch).", 0

        data_dir.mkdir(parents=True, exist_ok=True)
        for arcname in expected:
            rel = arcname.removeprefix("data/")
            out = (data_dir / rel).resolve()
            if not str(out).startswith(str(data_dir.resolve())):
                return False, f"Path escape blocked: {arcname}", 0
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(zf.read(arcname))
            restored += 1

    return True, f"Imported {restored} verified files into {data_dir}.", restored
