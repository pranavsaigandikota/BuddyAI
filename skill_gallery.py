"""Community skill & persona gallery with SHA-256 verification and security scanning."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from config import DATA_DIR
from skills import save as save_skill, scan_skill_content, slug, to_skill_markdown

GALLERY_DIR = DATA_DIR / "gallery"

BUILTIN_GALLERY: list[dict[str, Any]] = [
    {
        "kind": "skill",
        "name": "Morning Standup Summary",
        "description": "Summarize yesterday's git commits and open tasks into a concise standup note.",
        "inputs": ["repo_path"],
        "steps": [
            "Inspect recent git commits in the active workspace.",
            "List any open TODO items or failing tests.",
            "Format a 3-bullet standup summary.",
        ],
    },
    {
        "kind": "persona",
        "name": "Concise Code Reviewer",
        "description": "Direct, senior-engineer review persona focused on correctness, security, and minimal diffs.",
        "system_prompt": "Be concise, prioritize correctness and security boundaries, and cite exact file paths.",
    },
]


def verify_sha256(content: str, expected_sha256: str | None) -> bool:
    if not expected_sha256:
        return True
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return digest.lower() == expected_sha256.strip().lower()


def list_gallery() -> list[dict[str, Any]]:
    items = list(BUILTIN_GALLERY)
    if GALLERY_DIR.is_dir():
        for p in sorted(GALLERY_DIR.glob("*.json")):
            try:
                items.append(json.loads(p.read_text(encoding="utf-8")))
            except Exception:
                pass
    return items


def install_package(pkg: dict[str, Any], *, expected_sha256: str | None = None) -> dict[str, Any]:
    """Scan and verify a community skill or persona before installing."""
    kind = pkg.get("kind", "skill")
    if kind == "skill":
        md = to_skill_markdown(pkg)
        if not verify_sha256(md, expected_sha256):
            raise ValueError("Package SHA-256 checksum mismatch.")
        safe, findings = scan_skill_content(md)
        if not safe:
            raise ValueError(f"Package blocked by security scanner: {', '.join(findings)}")
        return save_skill(dict(pkg))

    if kind == "persona":
        prompt = str(pkg.get("system_prompt") or "")
        if not verify_sha256(prompt, expected_sha256):
            raise ValueError("Persona SHA-256 checksum mismatch.")
        safe, findings = scan_skill_content(prompt)
        if not safe:
            raise ValueError(f"Persona blocked by security scanner: {', '.join(findings)}")
        GALLERY_DIR.mkdir(parents=True, exist_ok=True)
        out_path = GALLERY_DIR / f"persona_{slug(pkg['name'])}.json"
        out_path.write_text(json.dumps(pkg, indent=2), encoding="utf-8")
        return {"installed": True, "path": str(out_path), "name": pkg["name"]}

    raise ValueError(f"Unknown package kind: {kind}")
