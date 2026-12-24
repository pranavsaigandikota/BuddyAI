"""Keep a model running on this PC by measuring it, not by guessing from its size.

Two placements are possible for each request without restarting Ollama or touching other programs:

    auto   the engine shares the model between graphics card and processor as it sees fit (the normal case)
    cpu    the graphics card is left alone

``auto`` is right most of the time. On a crowded graphics card it can be many times slower than ``cpu``, or crash the
engine. ``Fitter`` notices both from real replies, switches, compares the measured speeds, and keeps the faster one.
A switch lasts ``TRIAL_S`` because the graphics card may be free again later.

``choose`` picks between fully tested setups (see scripts/fit_check.py): real tasks first, then speed.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Callable

from config import LLM

log = logging.getLogger("jarvis.fit")

TRIAL_S = 600.0            # how long a switch lasts before the normal placement gets another chance
CRASH_WINDOW_S = 180.0     # a second crash within this time means a plain retry did not help
SLOW_TOK_S = 5.0           # slower than most people read
STILL_LOADED_S = 0.25      # a retry that loads faster than this found the model still in memory (a real reload takes seconds)
FASTER = 1.2               # a switch must be clearly faster to stay
CPU = {"num_gpu": 0}

_ENGINE_DOWN = re.compile(
    r"forcibly closed|connection (?:was )?(?:reset|refused|aborted)|actively refused|wsarecv|\bEOF\b|out of memory|"
    r"unable to allocate|failed to allocate|(?:runner|llama.?server).{0,60}(?:terminated|exited|crash|stopped|not respond|error)|"
    r"(?:failed|unable) to load model|model failed to load", re.I)


def engine_down(reason: str) -> bool:
    """True when the engine itself failed, as opposed to a request it could not understand."""
    return bool(_ENGINE_DOWN.search(reason or ""))


def _placement(model: str) -> dict[str, float]:
    """Size of ``model`` and how much of it is on the graphics card, in GB. Empty when it is not loaded."""
    import auto_runtime

    for m in auto_runtime.loaded_models_sync(LLM.host):
        if auto_runtime._same_model(str(m.get("name") or ""), model):
            return {"size": int(m.get("size") or 0) / 2**30, "gpu": int(m.get("size_vram") or 0) / 2**30}
    return {}


def _room(model: str) -> dict[str, float]:
    """What the model needs and what is free right now, in GB."""
    import auto_runtime

    size = next((float(m.get("size") or 0) for m in auto_runtime._http_json(f"{LLM.host.rstrip('/')}/api/tags", timeout=20).get("models") or []
                 if auto_runtime._same_model(str(m.get("name") or ""), model)), 0.0) / 2**30
    return {"need": size * 1.15 + 0.5, "gpu": auto_runtime.detect_free_vram_gb(), "ram": auto_runtime.detect_free_ram_gb()}


def _record(kind: str, detail: str, resolved: bool) -> None:
    try:
        import auto_runtime

        auto_runtime.ledger.record_heal(kind, detail, resolved)
    except Exception:
        log.exception("could not record a repair")


def tested(model: str) -> dict[str, Any]:
    """The setup that won ``scripts/fit_check.py --apply`` for this model, or nothing."""
    try:
        import auto_runtime
        import pc_tools

        record = pc_tools._routing_cfg().get("fit_test") or {}
        return record if auto_runtime._same_model(str(record.get("model") or ""), model) else {}
    except Exception:
        return {}


class Fitter:
    """Remembers, per model, which placement works right now."""

    def __init__(self, room: Callable[[str], dict] = _room, placement: Callable[[str], dict] = _placement,
                 record: Callable[[str, str, bool], None] = _record, clock: Callable[[], float] = time.monotonic,
                 tested: Callable[[str], dict] = tested) -> None:
        self._tested = tested
        self._room, self._placement, self._record, self._clock = room, placement, record, clock
        self._lock = threading.RLock()
        self._state: dict[str, dict[str, Any]] = {}

    def _get(self, model: str) -> dict[str, Any]:
        return self._state.setdefault(model.lower().removesuffix(":latest"), {"cpu_until": 0.0, "settled_until": 0.0, "crash": -1e9, "speed": {}, "pin": None, "worked": False})

    def options(self, model: str) -> dict[str, int]:
        """Extra Ollama options for a request to ``model``. Normally empty."""
        with self._lock:
            s = self._get(model)
            if s["pin"] is not None:
                return dict(s["pin"])
            if s["cpu_until"] and self._clock() >= s["cpu_until"]:
                try:
                    room = self._room(model)
                    free = room.get("gpu", 0) >= room.get("need", 0)
                except Exception:
                    free = True
                if free:
                    s.update(cpu_until=0.0, speed={}, crash=-1e9)
                else:
                    s["cpu_until"] = self._clock() + TRIAL_S     # still crowded: going back would only fail again
            if s["cpu_until"]:
                return dict(CPU)
        return dict(CPU) if self._tested(model).get("placement") == "cpu" else {}

    def pin(self, model: str, options: dict[str, int] | None) -> None:
        """Hold ``model`` on one placement while it is being measured. None lets go."""
        with self._lock:
            self._get(model)["pin"] = options

    def apply(self, body: dict) -> dict:
        """``body`` with the placement added. A placement the caller chose is left alone."""
        extra = self.options(str(body.get("model") or ""))
        given = body.get("options") or {}
        return {**body, "options": {**given, **extra}} if extra and "num_gpu" not in given else body

    def _switch(self, model: str, s: dict, why: str) -> bool:
        try:
            room = self._room(model)
        except Exception as e:
            log.warning("could not check free memory, trying anyway: %s", e)
            room = {}
        if room.get("ram", 0) < room.get("need", 0):
            self._record("fit_no_room", f"{model}: {why}. It needs {room['need']:.1f} GB of memory and {room['ram']:.1f} GB is free.", False)
            return False
        s.update(cpu_until=self._clock() + TRIAL_S, worked=False)
        self._record("fit_cpu", f"{model}: {why}. Running it without the graphics card for now.", True)
        log.warning("%s: %s; leaving the graphics card alone for %.0f min", model, why, TRIAL_S / 60)
        return True

    def failed(self, model: str, reason: str) -> bool:
        """Call when a request failed. True means it is worth sending the same request again."""
        if not engine_down(reason):
            return False
        with self._lock:
            s, now = self._get(model), self._clock()
            if s["pin"] is not None:
                return False                    # a measurement must see the failure
            if s["cpu_until"]:
                # The simplest placement failed too, so the graphics card is not the cause.
                again = now - s["crash"] > CRASH_WINDOW_S
                s["crash"] = now
                return again
            repeat = now - s["crash"] < CRASH_WINDOW_S
            s["crash"] = now
            if not repeat:
                if s["worked"]:
                    return True                 # often only a dropped connection; ``finished`` tells the two apart
                try:
                    room = self._room(model)
                    if room.get("gpu", 0) >= room.get("need", 0):
                        return True             # there is room, so try once more the normal way
                except Exception:
                    return True
            return self._switch(model, s, "the engine stopped" + (" twice" if repeat else " while the graphics card was nearly full"))

    def finished(self, model: str, chunk: dict, options: dict | None = None) -> None:
        """Learn from the last chunk of a reply."""
        with self._lock:
            s = self._get(model)
            s["worked"] = s["worked"] or (options or {}).get("num_gpu") != 0
            load = chunk.get("load_duration")
            if load is not None and load / 1e9 < STILL_LOADED_S:
                # Ollama sometimes reuses a connection its engine has just closed, and that request fails at once.
                # The model is still in memory, so the engine never stopped and this must not count as a crash.
                s["crash"] = -1e9
        count, ns = int(chunk.get("eval_count") or 0), int(chunk.get("eval_duration") or 0)
        if count < 8 or ns <= 0:
            return                              # too short to say anything about speed
        speed = count / (ns / 1e9)
        with self._lock:
            s, now = self._get(model), self._clock()
            if s["pin"] is not None:
                return
            where = "cpu" if (options or {}).get("num_gpu") == 0 else "auto"
            s["speed"][where] = speed
            if where == "cpu":
                before = s["speed"].get("auto")
                if s["cpu_until"] and before and speed < before * FASTER:
                    s.update(cpu_until=0.0, settled_until=now + TRIAL_S)
                    self._record("fit_back", f"{model}: {speed:.1f} tokens/s without the graphics card, {before:.1f} with it. Went back.", True)
                return
            if speed >= SLOW_TOK_S or now < s["settled_until"]:
                return
        try:
            at = self._placement(model)         # asks Ollama, so not while holding the lock
        except Exception:
            return
        if at.get("size") and at["gpu"] < 0.9 * at["size"]:
            with self._lock:
                if not s["cpu_until"]:
                    self._switch(model, s, f"only {speed:.1f} tokens/s with {at['gpu']:.1f} of {at['size']:.1f} GB on the graphics card")

    def report(self) -> list[str]:
        """Plain sentences for the health check."""
        with self._lock:
            return [f"{m} is running without the graphics card for now, because that works better at the moment."
                    for m, s in list(self._state.items()) if s["cpu_until"] and self.options(m)]


fitter = Fitter()


# ------------------------------------------------------------------ is a test result still valid?
def fingerprint(model: str) -> dict[str, str]:
    """Everything a test result depends on. A result says nothing about a setup with a different fingerprint."""
    import subprocess

    import auto_runtime
    import hw_setup

    base, specs = LLM.host.rstrip("/"), hw_setup.detect_specs()
    tag = next((m for m in auto_runtime._http_json(f"{base}/api/tags", timeout=20).get("models") or []
                if auto_runtime._same_model(str(m.get("name") or ""), model)), {})
    driver = ""
    if specs.has_nvidia:
        try:
            driver = subprocess.run(["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"], capture_output=True, text=True,
                                    timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.split("\n")[0].strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return {"model": str(tag.get("digest") or "")[:12], "Ollama": str(auto_runtime._http_json(f"{base}/api/version").get("version") or ""),
            "graphics driver": driver, "graphics card": specs.gpu_name, "memory": f"{specs.ram_gb:.0f} GB"}


def changed(record: dict | None) -> list[str]:
    """What is different from when ``record`` was tested. Empty when it still holds, or when nothing was tested."""
    if not record:
        return []
    now = fingerprint(record["model"])
    if not now["model"]:
        return [f"{record['model']} is no longer installed"]
    return [f"{k} changed from {v or 'unknown'} to {now.get(k) or 'unknown'}" for k, v in record["fingerprint"].items() if now.get(k) != v]


def choose(setups: list[dict], max_seconds: float = 30.0) -> tuple[dict | None, str]:
    """The setup to use, and why. Each needs ``name``, ``runs`` (rows with task, seed, passed) and ``median_s``.

    The most accurate setup within the time limit wins, unless a faster one is not measurably worse on the same tasks.
    A setup that passed nothing is never chosen.
    """
    from agent_profile import sign_test

    ok = [s for s in setups if s.get("runs") and s["median_s"] <= max_seconds and any(r["passed"] for r in s["runs"])]
    if not ok:
        return None, f"No setup passed a task within {max_seconds:.0f} seconds."
    score = lambda s: sum(r["passed"] for r in s["runs"]) / len(s["runs"])
    best = max(ok, key=lambda s: (score(s), -s["median_s"]))
    top = {(r["task"], r["seed"]): r["passed"] for r in best["runs"]}
    for s in sorted(ok, key=lambda s: s["median_s"]):
        if s is best:
            break
        mine = {(r["task"], r["seed"]): r["passed"] for r in s["runs"]}
        if mine.keys() != top.keys():
            continue
        wins = sum(top[k] and not mine[k] for k in top)
        losses = sum(mine[k] and not top[k] for k in top)
        # Lean towards accuracy: "not measurably worse" also needs a score within 5 points.
        if score(best) - score(s) <= 0.05 and sign_test(wins, losses) >= 0.05:
            return s, f"As accurate as {best['name']} on these tasks, and faster."
    return best, "Passed the most real tasks within the time limit."
