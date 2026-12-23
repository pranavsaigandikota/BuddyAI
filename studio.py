"""Buddy studio: turns an idea into a short animated Blender film with a team of short-lived sub-agents.

Pipeline (each agent is created for its job and discarded when it's done):
  Director      idea -> logline, characters, location, props, story beats     (skills/studio/director.md)
  Shot planner  beats -> shot cards: size, angle, lens, one sealed camera move (skills/studio/shots.md)
  Set builder   lays the set out (deterministic) and builds it once in headless Blender
  Shot agents   one per shot, in parallel: preview render -> critic (vision) -> one fix -> final render
  Editor        title card + shots -> final.mp4, plus a story/shot-list sheet

Agents only produce small JSON; ``blender_kit/studio_blender.py`` turns it into scenes. Blender runs in the
background at low priority with no window, so the user keeps working.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import os
import random
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from config import documents_dir
from core import bus

log = logging.getLogger("jarvis.studio")

ROOT = Path(__file__).resolve().parent
KIT = ROOT / "blender_kit" / "studio_blender.py"
SKILLS = ROOT / "skills" / "studio"
CREATIONS = documents_dir() / "creations"
MAX_BLENDERS = 2  # parallel Blender renders (GPU memory is shared with the local LLM)


def _find_blender() -> str:
    if os.environ.get("BLENDER_EXE") and Path(os.environ["BLENDER_EXE"]).exists():
        return os.environ["BLENDER_EXE"]
    found = sorted((Path.home() / "Tools").glob("blender-*/blender.exe"), reverse=True)
    found += sorted(Path(r"C:\Program Files\Blender Foundation").glob("Blender */blender.exe"), reverse=True)
    for p in found:
        m = re.search(r"(\d+)\.(\d+)", str(p.parent.name))
        if m and (int(m.group(1)), int(m.group(2))) >= (4, 2):
            return str(p)
    return str(found[0]) if found else "blender"


BLENDER = _find_blender()

MOODS = ["day", "golden_hour", "sunset", "night", "overcast", "studio", "space", "neon", "underwater", "dawn"]
GROUNDS = ["grass", "sand", "desert", "asphalt", "concrete", "snow", "water", "moon", "mars", "studio", "wood", "forest", "neon_city", "seabed"]
KINDS = ["humanoid", "robot", "blob", "bird", "drone", "spaceship", "car", "ball", "fish", "animal"]
PROPS = ["tree", "pine", "rock", "house", "building", "lamp", "crystal", "mountain", "cloud", "planet", "table", "bench", "fence",
         "pillar", "tower", "box", "sphere", "cylinder", "flower", "mushroom", "portal", "campfire", "stars"]
DOES = ["idle", "walk", "run", "jump", "wave", "fly", "hover", "swim", "drive", "spin", "dance", "celebrate", "fall", "appear", "vanish", "look"]
SIZES = ["extreme_wide", "wide", "full", "medium", "close", "extreme_close"]
ANGLES = ["eye", "low", "high", "overhead", "dutch"]
SIDE_NAMES = ["front", "front_left", "left", "back_left", "back", "back_right", "right", "front_right"]
MOVES = ["static", "push_in", "pull_out", "truck_left", "truck_right", "pan_left", "pan_right", "tilt_up", "tilt_down",
         "crane_up", "crane_down", "orbit_left", "orbit_right", "follow", "dolly_zoom", "handheld"]
LENSES = [18, 24, 28, 35, 50, 85, 135]
TRAVEL = {"walk": 4.0, "run": 7.0, "drive": 12.0, "fly": 7.0, "swim": 5.0}


def _skill(name: str) -> str:
    try:
        return re.sub(r"<!--.*?-->", "", (SKILLS / f"{name}.md").read_text(encoding="utf-8"), flags=re.S).strip()
    except OSError:
        return ""


# ============================================================================ Blender runner
def run_blender(job: dict, blend: Path | None, job_path: Path, timeout: float = 1200) -> dict:
    job_path.write_text(json.dumps(job), encoding="utf-8")
    cmd = [BLENDER, "-b"] + ([str(blend)] if blend else []) + ["--factory-startup", "-P", str(KIT), "--", str(job_path)]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, creationflags=flags)
    except subprocess.TimeoutExpired:
        return {"error": f"Blender timed out after {timeout:.0f}s"}
    for line in reversed(p.stdout.splitlines()):
        if line.startswith("JARVIS_OK"):
            return json.loads(line[len("JARVIS_OK"):].strip() or "{}")
        if line.startswith("JARVIS_FAIL"):
            log.warning("blender job %s failed:\n%s", job_path.name, p.stdout[-2500:])
            return {"error": line[len("JARVIS_FAIL"):].strip()}
    return {"error": f"Blender exited {p.returncode}: {(p.stderr or p.stdout)[-400:]}"}


# ============================================================================ agent specs
DIRECTOR_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "logline": {"type": "string"},
        "mood": {"type": "string", "enum": MOODS},
        "ground": {"type": "string", "enum": GROUNDS},
        "fog": {"type": "number"},
        "characters": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "kind": {"type": "string", "enum": KINDS},
            "color": {"type": "string", "description": "hex like #3a6fd8"}, "role": {"type": "string"}},
            "required": ["name", "kind", "color"]}},
        "props": {"type": "array", "items": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": PROPS}, "count": {"type": "integer"},
            "placement": {"type": "string", "enum": ["near", "left", "right", "background", "scattered"]},
            "color": {"type": "string"}}, "required": ["kind", "placement"]}},
        "beats": {"type": "array", "items": {"type": "object", "properties": {
            "summary": {"type": "string"}, "who": {"type": "string"}, "action": {"type": "string", "enum": DOES},
            "target": {"type": "string", "description": "a character name, a prop kind, or ''"}},
            "required": ["summary", "who", "action"]}},
    },
    "required": ["title", "logline", "mood", "ground", "characters", "props", "beats"],
}

SHOTS_SCHEMA = {
    "type": "object",
    "properties": {"shots": {"type": "array", "items": {"type": "object", "properties": {
        "beat": {"type": "integer"},
        "purpose": {"type": "string"},
        "seconds": {"type": "number"},
        "subject": {"type": "string"},
        "size": {"type": "string", "enum": SIZES},
        "angle": {"type": "string", "enum": ANGLES},
        "side": {"type": "string", "enum": SIDE_NAMES},
        "lens": {"type": "integer", "enum": LENSES},
        "move": {"type": "string", "enum": MOVES},
        "amount": {"type": "number"},
        "actions": {"type": "array", "items": {"type": "object", "properties": {
            "who": {"type": "string"}, "do": {"type": "string", "enum": DOES}, "target": {"type": "string"},
            "start": {"type": "number"}, "end": {"type": "number"}}, "required": ["who", "do"]}},
    }, "required": ["purpose", "seconds", "subject", "size", "angle", "side", "lens", "move", "actions"]}}},
    "required": ["shots"],
}

CRITIC_SCHEMA = {
    "type": "object",
    "properties": {
        "subject_visible": {"type": "boolean"},
        "subject_size": {"type": "string", "enum": ["too_small", "good", "too_big", "cut_off"]},
        "exposure": {"type": "string", "enum": ["too_dark", "good", "too_bright"]},
        "notes": {"type": "string"},
    },
    "required": ["subject_visible", "subject_size", "exposure", "notes"],
}


@dataclass
class StudioResult:
    status: str
    summary: str
    steps: list = field(default_factory=list)
    path: str = ""


class Studio:
    def __init__(self, client) -> None:
        self.client = client
        self.task: asyncio.Task | None = None
        self.goal = ""
        self.on_finished = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.last_film: Path | None = None
        self._procs: set = set()

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    def start(self, idea: str, seconds: float = 20) -> str:
        if self.running:
            return f"The studio is already making: {self.goal}. Say stop to cancel it first."
        self.goal = idea.strip()
        seconds = max(8.0, min(60.0, float(seconds or 20)))
        self.task = asyncio.create_task(self._run(self.goal, seconds))
        return (f"Film started in the background (NOT finished yet): about {seconds:.0f}s long. A director, shot planner and "
                "one Blender agent per shot are on it; you'll be told when it's ready. Tell the user it's underway.")

    def cancel(self) -> bool:
        if self.running:
            self.task.cancel()
            return True
        return False

    def play_last(self) -> str:
        if not self.last_film or not self.last_film.exists():
            films = sorted(CREATIONS.glob("*/final.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
            self.last_film = films[0] if films else None
        if not self.last_film:
            return "No finished film yet."
        os.startfile(str(self.last_film))  # noqa: S606 - opens the user's own video in their default player
        return f"Playing {self.last_film.parent.name}."

    # ------------------------------------------------------------ pipeline
    async def _run(self, idea: str, seconds: float) -> None:
        t0 = time.perf_counter()
        bus.emit("studio_start", {"idea": idea})
        bus.emit("hint", f"\U0001f3ac Studio: directing \u201c{idea[:60]}\u201d")
        folder = CREATIONS / f"{time.strftime('%Y-%m-%d_%H%M')}_{re.sub(r'[^a-z0-9]+', '-', idea.lower())[:40].strip('-')}"
        work = folder / "work"
        work.mkdir(parents=True, exist_ok=True)
        result = StudioResult("failed", "The studio hit a problem.")
        try:
            story = await self._director(idea, seconds)
            bus.emit("hint", f"\U0001f3ac Director: \u201c{story['title']}\u201d \u2013 {story['logline'][:90]}")
            plan = await self._shot_planner(story, seconds)
            set_spec, names = self._layout(story)
            shots = self._resolve(plan, story, set_spec, names)
            bus.emit("hint", f"\U0001f3ac {len(shots)} shots planned; building the set")
            blend = folder / "set.blend"
            r = await asyncio.to_thread(run_blender, {"kind": "set", "set": set_spec, "out": str(blend), "seed": 7}, None, work / "set.json")
            if r.get("error"):
                raise RuntimeError(f"set build failed: {r['error']}")
            sem = asyncio.Semaphore(MAX_BLENDERS)
            title_job = asyncio.to_thread(run_blender, {"kind": "title", "text": story["title"], "subtitle": story["logline"][:90],
                                                        "seconds": 2.5, "out": str(work / "title.mp4")}, None, work / "title.json")
            outs = await asyncio.gather(title_job, *[self._shot_agent(i, s, blend, folder, work, sem, story) for i, s in enumerate(shots)])
            clips = [str(work / "title.mp4")] if not outs[0].get("error") else []
            notes = []
            for i, o in enumerate(outs[1:]):
                if o.get("video"):
                    clips.append(o["video"])
                notes.append(o.get("note", ""))
            if len(clips) < 2:
                raise RuntimeError("no shots rendered: " + "; ".join(str(o.get("error")) for o in outs[1:] if o.get("error"))[:300])
            bus.emit("hint", "\U0001f3ac Editor: cutting the film together")
            final = folder / "final.mp4"
            r = await asyncio.to_thread(run_blender, {"kind": "edit", "clips": clips, "out": str(final)}, None, work / "edit.json")
            if r.get("error"):
                raise RuntimeError(f"edit failed: {r['error']}")
            self.last_film = final
            self._write_sheet(folder, idea, story, shots, notes)
            for j in work.glob("*.json"):
                j.unlink(missing_ok=True)
            secs = sum(s["seconds"] for s in shots) + 2.5
            result = StudioResult("done", f"Your film \u201c{story['title']}\u201d is ready: {len(clips) - 1} shots, about {secs:.0f} seconds. "
                                          f"{story['logline']} It's in your creations folder. Say \u201cplay it\u201d to watch.",
                                  [None] * len(shots), str(final))
            log.info("studio done in %.0fs: %s", time.perf_counter() - t0, final)
        except asyncio.CancelledError:
            result = StudioResult("stopped", "Stopped.")
        except Exception as e:
            log.exception("studio failed")
            result = StudioResult("failed", f"The film didn't come together: {str(e)[:160]}")
        finally:
            bus.emit("studio_end", None)
        if self.on_finished:
            self.on_finished(result, idea)

    # ------------------------------------------------------------ agents
    async def _ask(self, system: str, user: str, schema: dict, temperature: float = 0.6, images: list[str] | None = None,
                   num_predict: int = 1500) -> dict:
        msg = {"role": "user", "content": user}
        if images:
            msg["images"] = images
        for attempt in range(2):
            reply = await self.client.chat([{"role": "system", "content": system}, msg], fmt=schema,
                                           options={"temperature": temperature + 0.15 * attempt, "num_predict": num_predict,
                                                    "repeat_penalty": 1.05, "frequency_penalty": 0.0})
            try:
                return json.loads(reply.get("content") or "{}")
            except json.JSONDecodeError:
                continue
        raise RuntimeError("an agent returned unreadable JSON twice")

    async def _director(self, idea: str, seconds: float) -> dict:
        system = (_skill("director") + "\n\nYou are the DIRECTOR of a tiny stylised 3D animated short made from simple toy-like shapes. "
                  f"Characters can only be these kinds: {', '.join(KINDS)}. Props only: {', '.join(PROPS)}. "
                  f"Actions only: {', '.join(DOES)}. 1-3 characters, 2-6 prop entries, "
                  f"{max(3, min(6, round(seconds / 5)))} beats. Give characters short memorable names and distinct colours.")
        story = await self._ask(system, f"Idea: {idea}\nRuntime: about {seconds:.0f} seconds.", DIRECTOR_SCHEMA, 0.7)
        chars = [c for c in story.get("characters", []) if c.get("name")][:3]
        if not chars:
            chars = [{"name": "Hero", "kind": "humanoid", "color": "#3a6fd8"}]
        seen = set()
        for c in chars:
            c["name"] = re.sub(r"[^A-Za-z0-9 _-]", "", c["name"]).strip()[:20] or f"Char{len(seen)}"
            while c["name"] in seen:
                c["name"] += "2"
            seen.add(c["name"])
            c["kind"] = c.get("kind") if c.get("kind") in KINDS else "humanoid"
        story["characters"] = chars
        story["title"] = (story.get("title") or idea)[:60]
        story["logline"] = story.get("logline") or idea
        story["mood"] = story.get("mood") if story.get("mood") in MOODS else "golden_hour"
        story["ground"] = story.get("ground") if story.get("ground") in GROUNDS else "grass"
        story["props"] = [p for p in story.get("props", []) if p.get("kind") in PROPS][:6]
        story["beats"] = story.get("beats") or [{"summary": idea, "who": chars[0]["name"], "action": "walk", "target": ""}]
        log.info("director: %s | %s | %s", story["title"], story["logline"], [(c["name"], c["kind"]) for c in chars])
        return story

    async def _shot_planner(self, story: dict, seconds: float) -> list[dict]:
        n = max(3, min(10, round(seconds / 4)))
        names = [c["name"] for c in story["characters"]]
        beats = "\n".join(f"{i + 1}. {b.get('who')} {b.get('action')} {('-> ' + b['target']) if b.get('target') else ''}: {b.get('summary')}"
                          for i, b in enumerate(story["beats"]))
        system = (_skill("shots") + f"\n\nYou are the SHOT DIRECTOR. Plan exactly {n} shots totalling about {seconds:.0f} seconds "
                  "(each 2.5-6 s) that tell the beats in order. Subject = the character (or prop kind) the shot is about. "
                  f"Characters: {', '.join(names)}. 'actions' are what characters do DURING the shot (who/do/target; "
                  "start/end are 0-1 fractions of the shot). amount = move strength 0.2-1.")
        user = (f"Title: {story['title']}\nLogline: {story['logline']}\nLocation: {story['ground']} at {story['mood']}\n"
                f"Props: {', '.join(p['kind'] for p in story['props'])}\nBeats:\n{beats}")
        out = await self._ask(system, user, SHOTS_SCHEMA, 0.5, num_predict=2200)
        shots = out.get("shots") or []
        log.info("shot planner: %d shots", len(shots))
        return shots[:10]

    # ------------------------------------------------------------ deterministic set + continuity
    def _layout(self, story: dict) -> tuple[dict, dict]:
        rnd = random.Random(hash(story["title"]) & 0xFFFF)
        chars, names = [], {}
        starts = [(0.0, 0.0, 0), (2.5, 4.0, 180), (-2.5, 4.0, 180)]
        for c, (x, y, yaw) in zip(story["characters"], starts):
            z = 1.4 if c["kind"] in ("bird", "drone", "fish") else (2.0 if c["kind"] == "spaceship" else 0.0)
            chars.append({"name": c["name"], "kind": c["kind"], "color": c.get("color") or "#3a6fd8", "at": [x, y, z], "facing": yaw})
            names[c["name"].lower()] = (x, y, z)
        props = []
        for p in story["props"]:
            count = max(1, min(8, int(p.get("count") or 1)))
            if p["kind"] in ("mountain", "planet", "stars", "cloud"):
                count = min(count, 3)
            for k in range(count):
                place = p.get("placement", "scattered")
                if place == "near":
                    at = [rnd.choice((-1, 1)) * rnd.uniform(3, 5), rnd.uniform(4, 9)]
                elif place == "left":
                    at = [-rnd.uniform(4, 9), rnd.uniform(-2, 12)]
                elif place == "right":
                    at = [rnd.uniform(4, 9), rnd.uniform(-2, 12)]
                elif place == "background" or p["kind"] in ("mountain", "planet"):
                    at = [rnd.uniform(-25, 25), rnd.uniform(22, 60)]
                else:
                    a = rnd.uniform(0, math.tau)
                    d = rnd.uniform(6, 16)
                    at = [d * math.cos(a), d * math.sin(a)]
                    if abs(at[0]) < 2.5 and -2 < at[1] < 12:  # keep the action lane clear
                        at[0] += 4 if at[0] >= 0 else -4
                name = p["kind"] if k == 0 else f"{p['kind']}{k + 1}"
                props.append({"kind": p["kind"], "at": at, "name": name, "color": p.get("color"), "scale": rnd.uniform(0.85, 1.2)})
                names.setdefault(p["kind"], tuple(at) + (0.0,))
                names[name] = tuple(at) + (0.0,)
        return {"mood": story["mood"], "ground": story["ground"], "fog": max(0.0, min(1.0, float(story.get("fog") or 0.15))),
                "characters": chars, "props": props}, names

    def _resolve(self, plan: list[dict], story: dict, set_spec: dict, names: dict) -> list[dict]:
        """Turn shot cards into explicit positions, carrying every character's position/facing from shot to shot."""
        kinds = {c["name"]: c["kind"] for c in set_spec["characters"]}
        state = {c["name"]: {"at": list(c["at"]), "yaw": float(c["facing"]), "hidden": False} for c in set_spec["characters"]}
        lookup = {k.lower(): k for k in state}
        main = set_spec["characters"][0]["name"]

        def who_of(n):
            return lookup.get(str(n or "").lower().strip())

        def point_of(target, me):
            t = str(target or "").lower().strip()
            if t in lookup and lookup[t] != me:
                return list(state[lookup[t]]["at"])
            if t in names:
                return list(names[t])
            for k, v in names.items():
                if t and (t in k or k in t):
                    return list(v)
            return None

        shots = []
        for i, s in enumerate(plan or [{"subject": main, "actions": [{"who": main, "do": "walk"}]}]):
            secs = max(2.5, min(6.0, float(s.get("seconds") or 4)))
            start = [{"who": n, "at": list(v["at"]), "yaw": v["yaw"], "hidden": v["hidden"]} for n, v in state.items()]
            acts = []
            for a in (s.get("actions") or [])[:3]:
                who = who_of(a.get("who"))
                if not who:
                    continue
                do = a.get("do") if a.get("do") in DOES else "idle"
                if do == "drive" and kinds[who] != "car":
                    do = "walk"
                if do in ("fly", "hover") and kinds[who] not in ("bird", "drone", "spaceship", "fish"):
                    do = "jump" if do == "fly" else "idle"
                cur = state[who]
                p0 = list(cur["at"])
                yaw0 = cur["yaw"]
                tgt = point_of(a.get("target"), who)
                p1, yaw1 = list(p0), yaw0
                if do in TRAVEL:
                    if tgt:
                        dx, dy = tgt[0] - p0[0], tgt[1] - p0[1]
                        d = math.hypot(dx, dy) or 1.0
                        go = max(0.0, min(d - 1.4, TRAVEL[do] * secs / 4 * 1.5))
                        p1 = [p0[0] + dx / d * go, p0[1] + dy / d * go, p0[2]]
                    else:
                        r = math.radians(yaw0)
                        go = TRAVEL[do] * secs / 4
                        p1 = [p0[0] - math.sin(r) * go, p0[1] + math.cos(r) * go, p0[2]]
                    if do == "fly":
                        p1[2] = max(p0[2], 1.2) + (2.0 if not tgt else 0.0)
                    if (p1[0], p1[1]) != (p0[0], p0[1]):
                        yaw1 = math.degrees(math.atan2(-(p1[0] - p0[0]), p1[1] - p0[1]))
                elif tgt and do in ("look", "wave", "idle", "celebrate"):
                    yaw1 = math.degrees(math.atan2(-(tgt[0] - p0[0]), tgt[1] - p0[1]))
                yaw1 = yaw0 + ((yaw1 - yaw0 + 180) % 360 - 180)
                st, en = _frac(a.get("start"), 0.0), _frac(a.get("end"), 1.0)
                if en - st < 0.3:
                    st, en = 0.0, 1.0
                acts.append({"who": who, "do": do, "from": p0, "to": p1, "yaw0": yaw0, "yaw1": yaw1, "start": st, "end": en})
                cur["at"], cur["yaw"] = p1, yaw1
                if do == "vanish":
                    cur["hidden"] = True
                elif do == "appear":
                    cur["hidden"] = False
            subject = who_of(s.get("subject")) or (acts[0]["who"] if acts else main)
            if state.get(subject, {}).get("hidden"):
                subject = next((n for n, v in state.items() if not v["hidden"]), main)
            size = s.get("size") if s.get("size") in SIZES else "medium"
            move = s.get("move") if s.get("move") in MOVES else "static"
            if move == "static" and any(a["do"] in TRAVEL for a in acts if a["who"] == subject):
                move = "follow"
            shots.append({
                "id": f"shot{i + 1:02d}", "purpose": str(s.get("purpose") or "")[:120], "seconds": round(secs, 1), "subject": subject,
                "size": size, "angle": s.get("angle") if s.get("angle") in ANGLES else "eye",
                "side": s.get("side") if s.get("side") in SIDE_NAMES else "front_left",
                "lens": int(s.get("lens")) if s.get("lens") in LENSES else 35, "move": move,
                "amount": max(0.2, min(1.0, float(s.get("amount") or 0.5))), "start": start, "actions": acts,
            })
        return shots

    # ------------------------------------------------------------ one shot agent
    async def _shot_agent(self, i: int, shot: dict, blend: Path, folder: Path, work: Path, sem: asyncio.Semaphore, story: dict) -> dict:
        tag = f"Shot {i + 1}"
        note = ""
        async with sem:
            bus.emit("hint", f"\U0001f3ac {tag}: {shot['size']} {shot['move'].replace('_', ' ')} on {shot['subject']}")
            for attempt in range(2):
                pv = await asyncio.to_thread(run_blender, {"kind": "shot", "shot": shot, "preview": True, "out": str(work / shot["id"])},
                                             blend, work / f"{shot['id']}_p.json")
                if pv.get("error"):
                    log.warning("%s preview failed: %s", tag, pv["error"])
                    break
                verdict = await self._critic(shot, pv)
                fix = self._fix(shot, verdict)
                log.info("%s critic (pass %d): %s -> %s", tag, attempt + 1, verdict, fix or "accept")
                if not fix or attempt == 1:
                    note = verdict.get("notes", "")
                    break
                shot.update(fix)
            r = await asyncio.to_thread(run_blender, {"kind": "shot", "shot": shot, "out": str(folder / shot["id"]), "samples": 32,
                                                      "save_blend": True}, blend, work / f"{shot['id']}.json")
        if r.get("error"):
            log.warning("%s render failed: %s", tag, r["error"])
            return {"error": r["error"]}
        bus.emit("hint", f"\U0001f3ac {tag} rendered")
        return {"video": r["video"], "note": note}

    async def _critic(self, shot: dict, pv: dict) -> dict:
        imgs = []
        for k in ("mid", "end"):
            try:
                imgs.append(base64.b64encode(Path(pv[k]).read_bytes()).decode())
            except (KeyError, OSError):
                pass
        if not imgs:
            return {"subject_visible": True, "subject_size": "good", "exposure": "good", "notes": "no preview"}
        system = _skill("critic") + "\n\nYou are the CRITIC. Look at the frames (middle and end of the shot) and judge them."
        user = (f"Shot purpose: {shot['purpose']}\nSubject: {shot['subject']} (a simple toy-like 3D character or prop)\n"
                f"Intended framing: {shot['size'].replace('_', ' ')} shot, {shot['angle']} angle.")
        try:
            return await self._ask(system, user, CRITIC_SCHEMA, 0.1, images=imgs, num_predict=200)
        except Exception as e:
            return {"subject_visible": True, "subject_size": "good", "exposure": "good", "notes": f"critic unavailable: {e}"}

    @staticmethod
    def _fix(shot: dict, v: dict) -> dict:
        i = SIZES.index(shot["size"])
        if not v.get("subject_visible", True) or v.get("subject_size") == "too_small":
            return {"size": SIZES[min(len(SIZES) - 2, i + 1)]} if i < len(SIZES) - 2 else {"side": "front", "angle": "eye"}
        if v.get("subject_size") in ("too_big", "cut_off"):
            return {"size": SIZES[max(0, i - 1)]}
        if v.get("exposure") == "too_dark":
            return {"light_boost": 1.9}
        if v.get("exposure") == "too_bright":
            return {"light_boost": 0.55}
        return {}

    # ------------------------------------------------------------ paperwork
    @staticmethod
    def _write_sheet(folder: Path, idea: str, story: dict, shots: list[dict], notes: list[str]) -> None:
        lines = [f"# {story['title']}", "", f"*Idea:* {idea}", "", f"**Logline:** {story['logline']}", "",
                 f"**Location:** {story['ground']}, {story['mood']}", "", "## Characters"]
        lines += [f"- **{c['name']}** ({c['kind']}, {c.get('color')}) {c.get('role') or ''}" for c in story["characters"]]
        lines += ["", "## Beats"] + [f"{i + 1}. {b.get('summary')}" for i, b in enumerate(story["beats"])]
        lines += ["", "## Shot list", "", "| # | Dur | Purpose | Size / angle / lens | Move | Action | Critic |", "|---|---|---|---|---|---|---|"]
        for s, n in zip(shots, notes + [""] * len(shots)):
            act = "; ".join(f"{a['who']} {a['do']}" for a in s["actions"]) or "-"
            lines.append(f"| {s['id']} | {s['seconds']}s | {s['purpose']} | {s['size']} / {s['angle']} / {s['lens']}mm | "
                         f"{s['move']} | {act} | {n[:80]} |")
        lines += ["", "Each `shotNN.blend` opens in Blender 5.x for hand edits; `set.blend` is the shared set.",
                  "", "_Planned with skills adapted from 0xhughs/director-skills, AustinZ21/cinematic-skills, arjun988/blender-skills, "
                  "ifBars/blender-agent-studio, EL4CTEO/blender-skills and danjdewhurst/story-skills (MIT)._"]
        (folder / "story.md").write_text("\n".join(lines), encoding="utf-8")


def _frac(v, default: float) -> float:
    try:
        return max(0.0, min(1.0, float(v)))
    except (TypeError, ValueError):
        return default
