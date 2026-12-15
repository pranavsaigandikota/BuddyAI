"""Skills: browser workflows the user taught JARVIS once (teach.py), reusable by any agent or routine.

Stored as data/skills/<slug>.json; the planner sees name + description and can assign one to a task,
and the agent then gets the taught steps (with that run's inputs) as its instructions.
"""
from __future__ import annotations

import json
import logging
import re
import time

from config import DATA_DIR

log = logging.getLogger("jarvis.skills")

SKILLS_DIR = DATA_DIR / "skills"


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:50] or "skill"


def all_skills() -> list[dict]:
    out = []
    for p in sorted(SKILLS_DIR.glob("*.json")):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception as e:
            log.warning("skill %s unreadable: %s", p.name, e)
    return out


def get(name: str) -> dict | None:
    if not name:
        return None
    s = slug(name)
    p = SKILLS_DIR / f"{s}.json"
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    words = set(re.findall(r"[a-z0-9]{3,}", name.lower()))
    best = max(all_skills(), key=lambda k: len(words & set(re.findall(r"[a-z0-9]{3,}", k["name"].lower()))), default=None)
    if best and words & set(re.findall(r"[a-z0-9]{3,}", best["name"].lower())):
        return best
    return None


def save(skill: dict) -> dict:
    SKILLS_DIR.mkdir(parents=True, exist_ok=True)
    skill["slug"] = slug(skill["name"])
    skill.setdefault("created", time.strftime("%Y-%m-%d %H:%M"))
    (SKILLS_DIR / f"{skill['slug']}.json").write_text(json.dumps(skill, indent=1), encoding="utf-8")
    log.info("skill saved: %s", skill["name"])
    return skill


def delete(name: str) -> bool:
    s = get(name)
    if not s:
        return False
    (SKILLS_DIR / f"{s['slug']}.json").unlink(missing_ok=True)
    return True


def plan_lines() -> str:
    return "\n".join(f"- {s['name']}: {s.get('description', '')}" + (f" (inputs: {', '.join(s['inputs'])})" if s.get("inputs") else "")
                     for s in all_skills())


def instructions(skill: dict) -> str:
    steps = "\n".join(f"{i + 1}. {st}" for i, st in enumerate(skill.get("steps") or []))
    return f"Taught routine '{skill['name']}' (the user showed you how to do this; follow it, adapting to the inputs in your task):\n{steps}"
