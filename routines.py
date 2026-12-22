"""Routines: proactive, scheduled work for the agent team.

* brief  - runs on schedule and always reports (e.g. the morning brief from Gmail + Calendar + weather).
* watch  - checks something on schedule and alerts only when its condition is met with new information
           (price drops, a page changed, a meeting starts soon). Every check is logged to a tracker file.
* task   - any job on a schedule; reports its result.

Scheduled jobs run quietly (invisible browser, no pop-ups) and leave one job slot free for the user.
Alerts are spoken when the user is around and it isn't quiet hours; otherwise they're shown in the tray
and JARVIS mentions them the next time the user talks to it. Stored in data/routines.json.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from config import DATA_DIR
from core import bus

log = logging.getLogger("jarvis.routines")

STORE = DATA_DIR / "routines.json"
QUIET_HOURS = (22, 7)        # no spoken alerts from 22:00 to 07:00 (tray only)
CHECK_EVERY_S = 20
DAY_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

DEFAULTS = [
    {
        "name": "Morning brief", "kind": "brief", "schedule": "weekdays at 8:30",
        "goal": "Morning brief: (1) read my Gmail inbox and open the important unread emails from the last day; "
                "(2) list today's events on my Google Calendar with their times; (3) get today's weather forecast "
                "where I am. Report today's schedule, the emails that need my attention (most urgent first, one line "
                "each, with what I should do) and the weather.",
    },
    {
        "name": "Meeting heads-up", "kind": "watch", "schedule": "every 30 minutes on weekdays from 8am to 6pm",
        "goal": "Open my Google Calendar agenda (https://calendar.google.com/calendar/r/agenda) and find events that "
                "start within the next 45 minutes from now. Result: each such event's title, start time and "
                "location/meeting link, or exactly 'none'.",
        "alert_if": "an event starts within the next 45 minutes that wasn't already reported in the previous check",
    },
]

JUDGE_PROMPT = """You watch something for the user. Does this check result meet the alert condition?
Alert condition: {cond}
Check result ({now}): {new}
Reply as JSON:
- check: test the condition against the result in one short sentence, with the actual numbers/items (e.g. "1404 < 5000, so it is met").
- condition_met: true/false.
- message: one short spoken sentence for the user (max 30 words) about it."""

JUDGE_SCHEMA = {
    "type": "object",
    "properties": {"check": {"type": "string"}, "condition_met": {"type": "boolean"}, "message": {"type": "string"}},
    "required": ["check", "condition_met", "message"],
}

SAME_PROMPT = """Two checks of the same watch both triggered an alert. The user was already told about the first one.
Alert condition: {cond}
First ({prev_t}): {prev}
Now ({now}): {new}
Is "Now" about a DIFFERENT item/event/email than "First"? Updated numbers or a countdown for the same item is NOT different.
Reply as JSON: reason (one sentence), different true/false."""

SAME_SCHEMA = {
    "type": "object",
    "properties": {"reason": {"type": "string"}, "different": {"type": "boolean"}},
    "required": ["reason", "different"],
}


# ------------------------------------------------------------------ schedules
_TIME = r"(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?|noon|midnight"


def _hm(m: re.Match) -> tuple[int, int]:
    s = m.group(0).lower()
    if s == "noon":
        return 12, 0
    if s == "midnight":
        return 0, 0
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").replace(".", "")
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    return h % 24, mi % 60


def parse_schedule(text: str, now: datetime | None = None) -> dict | None:
    """'every 30 minutes on weekdays from 8am to 6pm', 'daily at 8:30', 'mon,thu at 18:00', 'in 20 minutes'."""
    t = (text or "").lower().strip()
    now = now or datetime.now()
    m = re.search(r"\bin (\d+)\s*(minutes?|mins?|hours?|hrs?)\b", t)
    if m:
        n = int(m.group(1)) * (60 if m.group(2).startswith("h") else 1)
        return {"once": (now + timedelta(minutes=n)).timestamp()}
    days = set(range(7))
    if re.search(r"\bweekdays?\b|\bwork ?days?\b", t):
        days = set(range(5))
    elif re.search(r"\bweekends?\b", t):
        days = {5, 6}
    else:
        named = {i for i, d in enumerate(DAY_NAMES) if re.search(rf"\b{d}(day|s|nesday|urday|sday|rsday)?s?\b", t)}
        days = named or days
    spec: dict = {"days": sorted(days)}
    m = re.search(r"\b(from|between)\s+(.+?)\s+(to|and|until)\s+(.+?)(\s|$)", t)
    if m:
        a, b = re.match(_TIME, m.group(2)), re.match(_TIME, m.group(4))
        if a and b:
            spec["window"] = [_hm(a), _hm(b)]
        t = t[: m.start()] + t[m.end():]
    m = re.search(r"\bevery\s+(\d+)?\s*(minutes?|mins?|hours?|hrs?)\b", t) or re.search(r"\b(hourly)\b", t)
    if m:
        if m.group(1) == "hourly":
            spec["every"] = 60
        else:
            n = int(m.group(1) or 1)
            spec["every"] = max(5, n * (60 if m.group(2).startswith("h") else 1))  # never more often than 5 min
        return spec
    times = [_hm(x) for x in re.finditer(_TIME, re.sub(r"\b(mon|tue|wed|thu|fri|sat|sun)\w*", " ", t)) if x.group(0).strip()]
    if not times:
        if "morning" in t:
            times = [(8, 0)]
        elif "evening" in t:
            times = [(18, 0)]
        elif "night" in t:
            times = [(21, 0)]
        else:
            return None
    spec["times"] = sorted(set(times))
    return spec


def next_run(spec: dict, after: datetime) -> float | None:
    if "once" in spec:
        return spec["once"] if spec["once"] > after.timestamp() else None
    days = set(spec.get("days") or range(7))
    if "every" in spec:
        cand = after + timedelta(minutes=spec["every"])
        win = spec.get("window")
        for _ in range(8 * 24 * 60 // max(spec["every"], 5) + 2):
            ok_day = cand.weekday() in days
            if win:
                start = cand.replace(hour=win[0][0], minute=win[0][1], second=0, microsecond=0)
                end = cand.replace(hour=win[1][0], minute=win[1][1], second=0, microsecond=0)
                if ok_day and start <= cand <= end:
                    return cand.timestamp()
                if ok_day and cand < start:
                    return start.timestamp()
                cand = (cand + timedelta(days=1)).replace(hour=win[0][0], minute=win[0][1], second=0, microsecond=0)
                if cand.weekday() in days:
                    return cand.timestamp()
                continue
            if ok_day:
                return cand.timestamp()
            cand = (cand + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return None
    for d in range(0, 8):
        day = after + timedelta(days=d)
        if day.weekday() not in days:
            continue
        for h, m in spec.get("times") or []:
            cand = day.replace(hour=h, minute=m, second=0, microsecond=0)
            if cand > after:
                return cand.timestamp()
    return None


def describe(spec: dict) -> str:
    if "once" in spec:
        return "once at " + datetime.fromtimestamp(spec["once"]).strftime("%a %H:%M")
    days = spec.get("days") or list(range(7))
    d = ("every day" if len(days) == 7 else "weekdays" if days == [0, 1, 2, 3, 4] else "weekends" if days == [5, 6]
         else ",".join(DAY_NAMES[i] for i in days))
    if "every" in spec:
        e = spec["every"]
        s = f"every {e // 60} h" if e % 60 == 0 else f"every {e} min"
        if spec.get("window"):
            (a, b), (c, e2) = spec["window"]
            s += f" {a:02d}:{b:02d}-{c:02d}:{e2:02d}"
        return f"{s}, {d}"
    return f"{d} at " + ", ".join(f"{h:02d}:{m:02d}" for h, m in spec["times"])


# ------------------------------------------------------------------ store
@dataclass
class Routine:
    name: str
    goal: str
    schedule: str
    kind: str = "brief"             # brief | watch | task
    alert_if: str = ""
    enabled: bool = True
    spec: dict = field(default_factory=dict)
    next_run: float = 0.0
    last_run: float = 0.0
    last_status: str = ""
    last_result: str = ""
    last_alert: str = ""
    login_nag_day: str = ""
    runs: int = 0
    bot_id: str = ""  # empty means the original shared agent team

    @property
    def id(self) -> str:
        return re.sub(r"[^a-z0-9]+", "-", self.name.lower()).strip("-")

    def line(self) -> str:
        state = "on" if self.enabled else "paused"
        nxt = datetime.fromtimestamp(self.next_run).strftime("%a %H:%M") if self.enabled and self.next_run else "-"
        last = f", last {self.last_status} {datetime.fromtimestamp(self.last_run):%a %H:%M}" if self.last_run else ""
        return f"{self.name} ({self.kind}, {describe(self.spec)}, {state}, next {nxt}{last})"


class Scheduler:
    def __init__(self, swarm, client, notify) -> None:
        """notify(title, text, speak: bool) delivers an alert (see Jarvis.alert)."""
        self.swarm, self.client, self.notify = swarm, client, notify
        self.routines: dict[str, Routine] = {}
        self.running: dict[str, int] = {}   # routine id -> job id (-1 for a bot turn)
        self.bot_runner = None  # async callback installed by the workspace
        self._load()
        swarm.on_routine_finished = self._finished

    # ---------------------------------------------------------- persistence
    def _load(self) -> None:
        raw = []
        try:
            raw = json.loads(STORE.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = DEFAULTS
        except Exception as e:
            log.warning("routines.json unreadable (%s); starting fresh", e)
        for r in raw:
            try:
                rt = Routine(**{k: v for k, v in r.items() if k in Routine.__dataclass_fields__})
            except TypeError:
                continue
            rt.spec = rt.spec or parse_schedule(rt.schedule) or {}
            if rt.spec and (not rt.next_run or rt.next_run < time.time() - 3600):
                rt.next_run = next_run(rt.spec, datetime.now()) or 0.0
            self.routines[rt.id] = rt
        self._save()

    def _save(self) -> None:
        try:
            STORE.write_text(json.dumps([asdict(r) for r in self.routines.values()], indent=1), encoding="utf-8")
        except Exception as e:
            log.warning("routines not saved: %s", e)
        bus.emit("routines", [{"id": r.id, "name": r.name, "line": r.line(), "schedule": r.schedule, "bot_id": r.bot_id, "last_status": r.last_status, "enabled": r.enabled} for r in self.routines.values()])

    def find(self, name: str) -> Routine | None:
        if not name:
            return None
        key = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        if key in self.routines:
            return self.routines[key]
        words = set(re.findall(r"[a-z0-9]{3,}", name.lower())) - {"routine", "the", "check", "job"}
        scored = [(len(words & set(re.findall(r"[a-z0-9]{3,}", r.name.lower() + " " + r.goal.lower()))), r)
                  for r in self.routines.values()]
        best = max(scored, key=lambda s: s[0], default=(0, None))
        return best[1] if best[0] else None

    # ---------------------------------------------------------- public API (event-loop side)
    def list_text(self) -> str:
        if not self.routines:
            return "No routines yet."
        return "Routines: " + " | ".join(r.line() for r in self.routines.values())

    def create(self, name: str, goal: str, schedule: str, kind: str = "brief", alert_if: str = "", bot_id: str = "") -> str:
        spec = parse_schedule(schedule)
        if not spec:
            return (f"I couldn't understand the schedule {schedule!r}. Use forms like 'every 30 minutes', "
                    "'daily at 8:30', 'weekdays at 9am', 'mon,thu at 18:00', 'every 2 hours from 9am to 5pm', 'in 20 minutes'.")
        if not name or not goal:
            return "A routine needs a name and a goal."
        kind = kind if kind in ("brief", "watch", "task") else "brief"
        if kind == "watch" and not alert_if:
            alert_if = "something meaningful changed since the previous check"
        r = Routine(name=name.strip()[:60], goal=goal.strip(), schedule=schedule, kind=kind, alert_if=alert_if.strip(), spec=spec)
        r.bot_id = bot_id.strip()
        if r.id in self.routines:
            return f"A routine called {r.name} already exists. Choose another name."
        r.next_run = next_run(spec, datetime.now()) or 0.0
        self.routines[r.id] = r
        self._save()
        log.info("routine created: %s", r.line())
        return f"Routine saved: {r.line()}."

    def update(self, name: str, goal: str = "", schedule: str = "", kind: str = "", alert_if: str = "") -> str:
        r = self.find(name)
        if not r:
            return f"No routine called {name!r}. {self.list_text()}"
        if schedule:
            spec = parse_schedule(schedule)
            if not spec:
                return f"I couldn't understand the schedule {schedule!r}."
            r.schedule, r.spec = schedule, spec
            r.next_run = next_run(spec, datetime.now()) or 0.0
        r.goal = goal or r.goal
        r.kind = kind if kind in ("brief", "watch", "task") else r.kind
        r.alert_if = alert_if or r.alert_if
        self._save()
        return f"Updated: {r.line()}."

    def delete(self, name: str) -> str:
        r = self.find(name)
        if not r:
            return f"No routine called {name!r}."
        self.routines.pop(r.id, None)
        self._save()
        return f"Deleted the routine {r.name}."

    def set_enabled(self, name: str, on: bool) -> str:
        r = self.find(name)
        if not r:
            return f"No routine called {name!r}."
        r.enabled = on
        if on:
            r.next_run = next_run(r.spec, datetime.now()) or 0.0
        self._save()
        return f"{'Resumed' if on else 'Paused'}: {r.line()}."

    def run_now(self, name: str) -> str:
        r = self.find(name)
        if not r:
            return f"No routine called {name!r}."
        return self._launch(r, manual=True)

    # ---------------------------------------------------------- loop
    async def loop(self) -> None:
        await asyncio.sleep(30)  # let JARVIS finish booting
        while True:
            try:
                self._tick()
            except Exception:
                log.exception("scheduler tick failed")
            await asyncio.sleep(CHECK_EVERY_S)

    def _tick(self) -> None:
        now = time.time()
        for r in list(self.routines.values()):
            if not r.enabled or not r.next_run or r.next_run > now or r.id in self.running:
                continue
            from swarm import MAX_JOBS

            if len(self.swarm.jobs) >= MAX_JOBS - 1:  # always leave the user a free job slot
                r.next_run = now + 120
                log.info("routine %s deferred 2 min: the agents are busy", r.name)
                continue
            self._launch(r)

    def _launch(self, r: Routine, manual: bool = False) -> str:
        if r.id in self.running:
            return f"{r.name} is already running."
        if r.bot_id:
            if self.bot_runner is None:
                r.last_status = "waiting for workspace"
                r.next_run = time.time() + 120
                self._save()
                return f"Couldn't start {r.name}: open the Buddy workspace first."
            self.running[r.id] = -1
            r.last_run = time.time()
            r.runs += 1
            nxt = next_run(r.spec, datetime.now())
            r.enabled = bool(nxt)
            r.next_run = nxt or 0.0
            self._save()
            asyncio.create_task(self._run_bot(r, manual))
            return f"{r.name} started as a bot turn. The result will appear in its chat."
        goal = r.goal
        if r.kind == "watch" and r.last_result:
            goal += f"\n(Previous check result, for comparison: {r.last_result[:400]})"
        res = self.swarm.start(goal, origin={"routine": r.id, "name": r.name, "manual": manual})
        m = re.match(r"Job (\d+) started", res)
        if not m:
            r.next_run = time.time() + 120
            return f"Couldn't start {r.name} now: {res}"
        self.running[r.id] = int(m.group(1))
        r.last_run = time.time()
        r.runs += 1
        nxt = next_run(r.spec, datetime.now())
        if nxt is None:  # one-off
            r.enabled = False
        r.next_run = nxt or 0.0
        self._save()
        log.info("routine %s started (job %s)%s", r.name, m.group(1), " by request" if manual else "")
        return f"Running {r.name} now in the background; I'll report when it's done."

    async def _run_bot(self, r: Routine, manual: bool) -> None:
        try:
            result = await self.bot_runner(r.bot_id, r.name, r.goal)
            r.last_status = result.get("status", "failed")
            r.last_result = result.get("text", "")
            if r.last_status not in {"completed", "desktop job started"}:
                self.notify(r.name, f"Routine did not finish: {r.last_result}", False)
            self._track(r, r.last_result, None)
        except Exception as exc:
            r.last_status = "failed"
            r.last_result = str(exc)
            self.notify(r.name, f"Routine did not finish: {exc}", False)
        finally:
            self.running.pop(r.id, None)
            self._save()

    # ---------------------------------------------------------- results
    def _finished(self, job, status: str, summary: str) -> None:
        rid = (job.origin or {}).get("routine")
        r = self.routines.get(rid)
        self.running.pop(rid, None)
        if not r:
            return
        asyncio.get_running_loop().create_task(self._evaluate(r, job, status, summary))

    async def _evaluate(self, r: Routine, job, status: str, summary: str) -> None:
        manual = (job.origin or {}).get("manual", False)
        prev, prev_t = r.last_result, r.last_run
        r.last_status = status
        if status == "login":
            today = time.strftime("%Y-%m-%d")
            if r.login_nag_day != today or manual:
                r.login_nag_day = today
                self.notify(r.name, f"I couldn't run {r.name}: it {summary}. Turn on 'Show agent browser' in the tray "
                                    "menu, sign in once, then turn it off again.", True)
            self._save()
            return
        if status == "stopped":
            self._save()
            return
        if r.kind == "watch" and status in ("done", "ask_user"):
            verdict = await self._judge(r, prev, prev_t, summary)
            self._track(r, summary, verdict)
            r.last_result = summary
            if verdict.get("alert"):
                r.last_alert = verdict.get("message") or summary
                self.notify(r.name, r.last_alert, True)
            elif manual:
                self.notify(r.name, f"Nothing new: {summary}", True)
        else:
            r.last_result = summary
            self._track(r, summary, None)
            self.notify(r.name, summary if status != "failed" else f"{r.name} didn't work this time: {summary}", True)
        self._save()

    async def _ask(self, prompt: str, schema: dict) -> dict:
        msg = await self.client.chat([{"role": "user", "content": prompt}],
                                     options={"temperature": 0.0, "num_predict": 150}, fmt=schema)
        return json.loads(msg.get("content") or "{}")

    async def _judge(self, r: Routine, prev: str, prev_t: float, new: str) -> dict:
        now = datetime.now().strftime("%a %H:%M")
        then = datetime.fromtimestamp(prev_t).strftime("%a %H:%M") if prev_t else "-"
        try:
            v = await self._ask(JUDGE_PROMPT.format(cond=r.alert_if, now=now, new=new), JUDGE_SCHEMA)
            v["alert"] = bool(v.get("condition_met"))
            if v["alert"] and prev:
                old = await self._ask(JUDGE_PROMPT.format(cond=r.alert_if, now=then, new=prev), JUDGE_SCHEMA)
                if old.get("condition_met"):  # the user already heard about it unless this is a different thing
                    same = await self._ask(SAME_PROMPT.format(cond=r.alert_if, prev=prev, prev_t=then, new=new, now=now), SAME_SCHEMA)
                    v["alert"] = bool(same.get("different"))
                    v["check"] = f"{v.get('check', '')} / repeat check: {same.get('reason', '')}"
            log.info("routine %s judge: %s -> alert=%s", r.name, v.get("check", "")[:160], v["alert"])
            return v
        except Exception as e:
            log.warning("routine judge failed: %s", e)
            return {"alert": False}

    def _track(self, r: Routine, result: str, verdict: dict | None) -> None:
        from swarm import WORKSPACE

        try:
            path = WORKSPACE / ("trackers" if r.kind == "watch" else "briefs") / f"{r.id}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            new = not path.exists()
            with path.open("a", encoding="utf-8") as f:
                if new:
                    f.write(f"# {r.name}\n\n{r.goal}\n")
                flag = " \u2014 **ALERT:** " + verdict.get("message", "") if verdict and verdict.get("alert") else ""
                f.write(f"\n## {datetime.now():%Y-%m-%d %H:%M}{flag}\n\n{result}\n")
        except Exception as e:
            log.warning("tracker not written: %s", e)


def in_quiet_hours(now: datetime | None = None) -> bool:
    h = (now or datetime.now()).hour
    a, b = QUIET_HOURS
    return h >= a or h < b
