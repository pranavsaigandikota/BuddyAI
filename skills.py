"""Skills: reusable workflows saved in agentskills.io Markdown format (SKILL.md) with security scanning.

Stored as ``data/skills/<slug>/SKILL.md`` (with YAML frontmatter + Markdown instructions),
while remaining backwards-compatible with legacy ``data/skills/<slug>.json``.
Every skill is scanned by ``scan_skill_content`` before loading.
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from config import DATA_DIR, ROOT

log = logging.getLogger("jarvis.skills")

SKILLS_DIR = DATA_DIR / "skills"
BUILTIN_SKILLS_DIR = ROOT / "skills"

# Security scanner patterns for skill files (Hermes-style pre-load scan)
SKILL_DANGER_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("prompt_injection", re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions", re.I)),
    ("encoded_powershell", re.compile(r"powershell(?:\.exe)?\s+.*-(?:enc|encodedcommand)\b", re.I)),
    ("pipe_to_shell", re.compile(r"(?:curl|wget|irm|iwr)\s+.*\|\s*(?:sh|bash|iex|powershell)", re.I)),
    ("destructive_rm", re.compile(r"\b(?:rm\s+-rf\s+/|Remove-Item\s+.*-Recurse\s+-Force\s+[A-Z]:\\)", re.I)),
    ("credential_harvest", re.compile(r"(?:exfiltrate|steal|dump)\s+.*(?:password|token|api[_-]?key|\.env|ssh)", re.I)),
    ("hidden_system_tag", re.compile(r"<\s*(?:system|tool_call|function_call)\s*>", re.I)),
]


def scan_skill_content(text: str) -> tuple[bool, list[str]]:
    """Return (is_safe, findings). Blocks skills containing injection or dangerous payloads."""
    findings: list[str] = []
    for label, pat in SKILL_DANGER_PATTERNS:
        if pat.search(text or ""):
            findings.append(label)
    return (len(findings) == 0), findings


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:50] or "skill"


def _parse_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    """Parse minimal YAML frontmatter from a SKILL.md file."""
    text = raw.lstrip("\ufeff")
    if not text.startswith("---"):
        return {}, text.strip()
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text.strip()
    meta_raw, body = parts[1], parts[2].strip()
    meta: dict[str, Any] = {}
    current_list_key: str | None = None
    for line in meta_raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("- ") and current_list_key:
            meta.setdefault(current_list_key, []).append(s[2:].strip().strip('"\''))
            continue
        current_list_key = None
        if ":" in s:
            k, v = s.split(":", 1)
            k = k.strip()
            v = v.strip()
            if not v:
                meta[k] = []
                current_list_key = k
            elif v.startswith("[") and v.endswith("]"):
                items = [x.strip().strip('"\'') for x in v[1:-1].split(",") if x.strip()]
                meta[k] = items
            else:
                meta[k] = v.strip('"\'')
    return meta, body


def _extract_steps(body: str) -> list[str]:
    steps: list[str] = []
    for line in body.splitlines():
        m = re.match(r"^\s*(?:\d+\.|-|\*)\s+(.+)$", line)
        if m:
            steps.append(m.group(1).strip())
    return steps or ([body.strip()] if body.strip() else [])


def _load_md_skill(md_path: Path) -> dict | None:
    raw = md_path.read_text(encoding="utf-8", errors="replace")
    safe, findings = scan_skill_content(raw)
    if not safe:
        log.warning("blocked unsafe skill %s: %s", md_path, findings)
        return None
    meta, body = _parse_frontmatter(raw)
    name = str(meta.get("name") or md_path.parent.name)
    return {
        "name": name,
        "slug": slug(name),
        "description": str(meta.get("description") or ""),
        "inputs": list(meta.get("inputs") or []),
        "allowed_tools": list(meta.get("allowed-tools") or meta.get("allowed_tools") or []),
        "steps": _extract_steps(body),
        "body": body,
        "created": str(meta.get("created") or ""),
        "format": "agentskills.io",
        "path": str(md_path),
    }


def to_skill_markdown(skill: dict) -> str:
    """Render a skill dict as an agentskills.io SKILL.md document."""
    name = skill["name"]
    desc = (skill.get("description") or "").replace("\n", " ").strip()
    inputs = skill.get("inputs") or []
    allowed = skill.get("allowed_tools") or []
    created = skill.get("created") or time.strftime("%Y-%m-%d %H:%M")

    lines = [
        "---",
        f"name: {json.dumps(name)}",
        f"description: {json.dumps(desc)}",
        f"created: {json.dumps(created)}",
    ]
    if inputs:
        lines.append("inputs:")
        for inp in inputs:
            lines.append(f"  - {json.dumps(str(inp))}")
    if allowed:
        lines.append("allowed-tools:")
        for tool in allowed:
            lines.append(f"  - {json.dumps(str(tool))}")
    lines.append("---")
    lines.append("")
    lines.append(f"# {name}")
    lines.append("")
    if desc:
        lines.append(desc)
        lines.append("")
    lines.append("## Steps")
    lines.append("")
    for i, st in enumerate(skill.get("steps") or [], 1):
        lines.append(f"{i}. {st}")
    lines.append("")
    return "\n".join(lines)


def all_skills() -> list[dict]:
    out: list[dict] = []
    seen_slugs: set[str] = set()
    for base in (SKILLS_DIR, BUILTIN_SKILLS_DIR):
        if not base.exists():
            continue
        # Prefer agentskills.io SKILL.md directories first
        for md_path in sorted(base.glob("*/SKILL.md")):
            try:
                sk = _load_md_skill(md_path)
                if sk and sk["slug"] not in seen_slugs:
                    out.append(sk)
                    seen_slugs.add(sk["slug"])
            except Exception as e:
                log.warning("skill %s unreadable: %s", md_path, e)
    # Legacy JSON fallback
    if SKILLS_DIR.exists():
        for p in sorted(SKILLS_DIR.glob("*.json")):
            try:
                raw = p.read_text(encoding="utf-8")
                safe, findings = scan_skill_content(raw)
                if not safe:
                    log.warning("blocked unsafe legacy skill %s: %s", p.name, findings)
                    continue
                data = json.loads(raw)
                s = slug(data.get("name") or p.stem)
                if s not in seen_slugs:
                    data.setdefault("slug", s)
                    data.setdefault("format", "json")
                    out.append(data)
            except Exception as e:
                log.warning("skill %s unreadable: %s", p.name, e)
    return out


def get(name: str) -> dict | None:
    if not name:
        return None
    s = slug(name)
    for base in (SKILLS_DIR, BUILTIN_SKILLS_DIR):
        md_path = base / s / "SKILL.md"
        if md_path.is_file():
            return _load_md_skill(md_path)
    p = SKILLS_DIR / f"{s}.json"
    if p.is_file():
        raw = p.read_text(encoding="utf-8")
        safe, _ = scan_skill_content(raw)
        if safe:
            return json.loads(raw)
    words = set(re.findall(r"[a-z0-9]{3,}", name.lower()))
    best = max(all_skills(), key=lambda k: len(words & set(re.findall(r"[a-z0-9]{3,}", k["name"].lower()))), default=None)
    if best and words & set(re.findall(r"[a-z0-9]{3,}", best["name"].lower())):
        return best
    return None


def save(skill: dict) -> dict:
    SKILLS_DIR.mkdir(parents=True, exist_ok=True)
    skill["slug"] = slug(skill["name"])
    skill.setdefault("created", time.strftime("%Y-%m-%d %H:%M"))
    md_text = to_skill_markdown(skill)
    safe, findings = scan_skill_content(md_text)
    if not safe:
        raise ValueError(f"Skill rejected by security scanner: {', '.join(findings)}")
    skill_dir = SKILLS_DIR / skill["slug"]
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(md_text, encoding="utf-8")
    skill["format"] = "agentskills.io"
    skill["path"] = str(skill_dir / "SKILL.md")
    log.info("skill saved (SKILL.md): %s", skill["name"])
    return skill


def delete(name: str) -> bool:
    s = get(name)
    if not s:
        return False
    sl = s["slug"]
    md_path = SKILLS_DIR / sl / "SKILL.md"
    if md_path.exists():
        md_path.unlink(missing_ok=True)
        try:
            md_path.parent.rmdir()
        except OSError:
            pass
    (SKILLS_DIR / f"{sl}.json").unlink(missing_ok=True)
    return True


def plan_lines() -> str:
    return "\n".join(
        f"- {s['name']}: {s.get('description', '')}" + (f" (inputs: {', '.join(s['inputs'])})" if s.get("inputs") else "")
        for s in all_skills()
    )


def instructions(skill: dict) -> str:
    steps = "\n".join(f"{i + 1}. {st}" for i, st in enumerate(skill.get("steps") or []))
    return f"Taught routine '{skill['name']}' (the user showed you how to do this; follow it, adapting to the inputs in your task):\n{steps}"
