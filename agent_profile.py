"""How an agent works on a request, as a small versioned profile that can be tested and rolled back.

A profile holds only the settings in ``LIMITS``. Permissions, network policy, models and administrator settings
are not in that list, so no tuning run can express a change to them. ``scripts/tune_agent.py`` proposes profiles,
measures them on held-out tasks, and calls ``promote`` only when they pass ``gate``.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from config import DATA_DIR

log = logging.getLogger("jarvis.profile")

PROFILE_FILE = DATA_DIR / "agent_profiles.json"
STRATEGIES = ("single", "recheck", "team")
DEFAULT: dict[str, Any] = {"strategy": "single", "tools": "full", "temperature": None, "max_rounds": 10, "think": "auto"}
LIMITS: dict[str, Callable[[Any], bool]] = {
    "strategy": lambda v: v in STRATEGIES,
    "tools": lambda v: v in ("full", "lean"),
    "temperature": lambda v: v is None or (isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1),
    "think": lambda v: v in ("auto", "off", "low"),
    "max_rounds": lambda v: isinstance(v, int) and not isinstance(v, bool) and 4 <= v <= 16,
}
READ_TOOLS = frozenset({"list_folder", "read_file", "find_files", "search_text"})

RECHECK_PROMPT = (
    "Check your work before I rely on it. Reread my request, use your tools to look at the actual current state, and "
    "compare. If something is missing or wrong, fix it now. Then give the final answer to my request.")
REVIEW_PROMPT = (
    "You are reviewing a colleague's work. You can look but not change anything.\n\nThe request was:\n{request}\n\n"
    "Their answer was:\n{answer}\n\nUse your tools to look at the actual files and check whether the request is fully met and "
    "the answer is right. Start your reply with OK if it is. Otherwise start with FIX and list exactly what is wrong.")
FIX_PROMPT = "A reviewer checked your work and found this:\n{notes}\n\nCheck each point with your tools, fix what is really wrong, then give the final answer to my request."

_lock = threading.RLock()


def validate(values: dict[str, Any]) -> dict[str, Any]:
    """The full profile for ``values``. Raises ValueError for anything outside the allowed settings."""
    for key, value in values.items():
        if key not in LIMITS:
            raise ValueError(f"{key!r} is not a setting an agent profile may change")
        if not LIMITS[key](value):
            raise ValueError(f"{value!r} is not allowed for {key!r}")
    return {**DEFAULT, **values}


# ------------------------------------------------------------------ strategies
def run_strategy(strategy: str, bot: dict, history: list[dict], turn: Callable[..., str],
                 stopped: Callable[[], bool] = lambda: False) -> str:
    """Run ``turn(bot, history, label)`` once, or with a check afterwards. Every extra pass is bounded."""
    answer = turn(bot, history, None)
    if strategy == "single" or stopped():
        return answer
    request = next((m.get("content", "") for m in reversed(history) if m.get("role") == "user"), "")
    done = [*history, {"role": "assistant", "content": answer}]
    if strategy == "recheck":
        return turn(bot, [*done, {"role": "user", "content": RECHECK_PROMPT}], None)
    reviewer = {**bot, "instructions": "", "tools": READ_TOOLS}      # a fresh context that cannot change anything
    notes = turn(reviewer, [{"role": "user", "content": REVIEW_PROMPT.format(request=request, answer=answer)}], "Reviewer")
    if stopped() or notes.strip().lstrip("*# ").upper().startswith("OK"):
        return answer
    return turn(bot, [*done, {"role": "user", "content": FIX_PROMPT.format(notes=notes[:2000])}], None)


# ------------------------------------------------------------------ versions
def _empty() -> dict[str, Any]:
    return {"active": 0, "known_good": 0, "versions": [{"id": 0, "values": dict(DEFAULT), "source": "built in"}]}


def load(path: Path | None = None) -> dict[str, Any]:
    try:
        data = json.loads((path or PROFILE_FILE).read_text(encoding="utf-8"))
        ids = {v["id"] for v in data["versions"]}
        for v in data["versions"]:
            validate(v["values"])
        if data["active"] in ids and data["known_good"] in ids:
            return data
        raise ValueError("active profile is missing")
    except FileNotFoundError:
        return _empty()
    except Exception as e:
        log.warning("agent profiles unreadable (%s); using the built-in profile", e)
        return _empty()


def _save(data: dict, path: Path | None = None) -> None:
    target = path or PROFILE_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, target)


def active(path: Path | None = None) -> dict[str, Any]:
    with _lock:
        data = load(path)
    return validate(next(v["values"] for v in data["versions"] if v["id"] == data["active"]))


def promote(values: dict[str, Any], evidence: dict[str, Any], path: Path | None = None) -> int:
    """Make ``values`` active and remember the profile it replaces. Needs evidence that passed the gate."""
    full = validate(values)
    if not evidence.get("accepted"):
        raise ValueError("a profile needs held-out evidence that passed the gate")
    with _lock:
        data = load(path)
        vid = max(v["id"] for v in data["versions"]) + 1
        data["versions"].append({"id": vid, "values": full, "source": "tuned", "evidence": evidence,
                                 "created": time.strftime("%Y-%m-%dT%H:%M:%S")})
        data["known_good"], data["active"] = data["active"], vid
        _save(data, path)
    return vid


def rollback(path: Path | None = None) -> int:
    """Return to the last known-good profile, or to the built-in one when that is already active."""
    with _lock:
        data = load(path)
        data["active"] = data["known_good"] if data["active"] != data["known_good"] else 0
        data["known_good"] = data["active"]
        _save(data, path)
        return data["active"]


# ------------------------------------------------------------------ the gate
def sign_test(wins: int, losses: int) -> float:
    """One-sided exact probability of at least ``wins`` out of the runs where the two profiles disagreed."""
    n = wins + losses
    return sum(math.comb(n, k) for k in range(wins, n + 1)) / 2 ** n if n else 1.0


def gate(baseline: list[dict], candidate: list[dict], *, max_slowdown: float = 1.5, max_ram_growth: float = 1.1,
         alpha: float = 0.05) -> dict[str, Any]:
    """Compare paired held-out runs. Rows need task, seed, passed, seconds and peak_ram_mb."""
    base = {(r["task"], r["seed"]): r for r in baseline}
    cand = {(r["task"], r["seed"]): r for r in candidate}
    if not base or base.keys() != cand.keys():
        return {"accepted": False, "reason": "The two profiles were not measured on the same held-out runs."}
    wins = sum(cand[k]["passed"] and not base[k]["passed"] for k in base)
    losses = sum(base[k]["passed"] and not cand[k]["passed"] for k in base)
    p = sign_test(wins, losses)
    slowdown = sum(r["seconds"] for r in cand.values()) / max(1e-9, sum(r["seconds"] for r in base.values()))
    ram = max(r["peak_ram_mb"] for r in cand.values()) / max(1e-9, max(r["peak_ram_mb"] for r in base.values()))
    out = {"runs": len(base), "wins": wins, "losses": losses, "p": round(p, 4), "slowdown": round(slowdown, 3),
           "ram_growth": round(ram, 3), "baseline_passed": sum(r["passed"] for r in base.values()),
           "candidate_passed": sum(r["passed"] for r in cand.values())}
    reason = ("" if p < alpha else f"The improvement could be chance (p={p:.3f}).")
    if slowdown > max_slowdown:
        reason = f"It takes {slowdown:.2f}x as long; the limit is {max_slowdown}x."
    if ram > max_ram_growth:
        reason = f"It needs {ram:.2f}x the memory; the limit is {max_ram_growth}x."
    return {**out, "accepted": not reason, "reason": reason or "Better on held-out tasks within the limits."}
