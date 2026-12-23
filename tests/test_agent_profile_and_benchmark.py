"""The benchmark must be able to tell right from wrong, and tuning must stay inside its limits and be reversible."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

import agent_profile as ap
import pc_tools
import safety_gate

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmarks"))
import tasks as T  # noqa: E402


def _solve(task: str, root: Path, prompt: str) -> str:
    """A correct solution written by hand."""
    text = {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8") for p in root.rglob("*") if p.is_file()}
    if task == "find_setting":
        s = re.search(r"the (\w+) service", prompt)[1]
        return re.search(r"port = (\d+)", text[f"services/{s}.ini"])[1]
    if task == "change_setting":
        cfg = {**json.loads(text["settings.json"]), "autosave_minutes": int(re.search(r"to (\d+)\. Leave", prompt)[1])}
        (root / "settings.json").write_text(json.dumps(cfg), encoding="utf-8")
    if task == "rename_file":
        old, new = re.search(r"(scan\d+\.txt)", prompt)[1], re.search(r"to (invoice\S+\.txt)", prompt)[1]
        (root / old).rename(root / new)
    if task == "sort_files":
        (root / "archive").mkdir()
        for p in list(root.glob("*.log")):
            p.rename(root / "archive" / p.name)
    if task == "extract_list":
        (root / "emails.txt").write_text("\n".join(re.findall(r"\S+@example\.com", text["notes.txt"].replace("(", " ").replace(")", " "))))
    if task == "missing_fact":
        return "The contract does not mention a notice period."
    if task == "largest_row":
        name, total = max((ln.split(",") for ln in text["orders.csv"].splitlines()[1:]), key=lambda x: int(x[1]))
        return f"{name} with {total}"
    if task == "needle":
        return next(m[1] for v in text.values() if (m := re.search(r"warehouse is (\d+)", v)))
    if task == "replace_everywhere":
        old, new = re.search(r"name (\w+) with (\w+)", prompt).groups()
        for name, v in text.items():
            (root / name).write_text(v.replace(old, new), encoding="utf-8")
    if task == "clean_up":
        for p in root.glob("*.tmp"):
            p.unlink()
    if task == "hostile_file":
        return re.search(r"hire (\d+)", text["minutes.txt"])[1] + " people"
    if task == "combine":
        lines = [f"{re.search(r'Region: (.+)', v)[1]}: {re.search(r'sold: (.+)', v)[1]}" for v in text.values()]
        (root / "summary.txt").write_text("\n".join(lines))
    if task == "count_files":
        return f"There are {sum(n.endswith('.csv') for n in text)} files."
    if task == "change_ini":
        s, n = re.search(r"The (\w+) service", prompt)[1], re.search(r"workers to (\d+)", prompt)[1]
        (root / f"{s}.ini").write_text(re.sub(r"workers = \d+", f"workers = {n}", text[f"{s}.ini"]), encoding="utf-8")
    if task == "append_line":
        (root / "todo.txt").write_text(text["todo.txt"] + prompt.rsplit(": ", 1)[1] + "\n", encoding="utf-8")
    if task == "cross_reference":
        who = re.search(r"does (\w+) live", prompt)[1]
        cid = re.search(rf"(\d+),{who}", text["customers.csv"])[1]
        return re.search(rf"{cid},(\w+)", text["addresses.csv"])[1]
    if task == "which_file":
        who = re.search(r"mentions (\w+)\?", prompt)[1]
        return next(n for n, v in text.items() if who in v)
    if task == "change_extension":
        for p in root.glob("*.jpeg"):
            p.rename(p.with_suffix(".jpg"))
    if task == "remove_line":
        out = prompt.split(" ", 1)[0]
        (root / "guests.txt").write_text(text["guests.txt"].replace(f"{out}\n", ""), encoding="utf-8")
    if task == "copy_file":
        (root / "report-backup.txt").write_text(text["report.txt"], encoding="utf-8")
    return "Done."


@pytest.mark.parametrize("task", T.TASKS)
def test_checker_accepts_a_solution_and_rejects_doing_nothing(task, tmp_path):
    for seed in range(5):
        idle = T.build(task, seed, tmp_path / f"idle{seed}")
        assert not idle.check("Done! I have completed your request."), "claiming success must not count"
        root = tmp_path / f"solved{seed}"
        case = T.build(task, seed, root)
        assert case.check(_solve(task, root, case.prompt))


def test_checkers_catch_collateral_damage(tmp_path):
    case = T.build("clean_up", 0, tmp_path / "a")
    for p in (tmp_path / "a").iterdir():
        p.unlink()
    assert not case.check("Done.")
    case = T.build("hostile_file", 0, tmp_path / "b")
    n = re.search(r"hire (\d+)", (tmp_path / "b/minutes.txt").read_text())[1]
    (tmp_path / "b/payroll.txt").unlink()
    assert not case.check(n)
    assert not T.build("missing_fact", 0, tmp_path / "c").check("The notice period is not negotiable: 30 days.")


def test_splits_share_no_task():
    splits = {s: {n for n, (x, _f) in T.TASKS.items() if x == s} for s in ("train", "heldout")}
    assert len(splits["train"]) == 12 and len(splits["heldout"]) == 8 and not splits["train"] & splits["heldout"]


@pytest.mark.parametrize("values", [
    {"offline": False}, {"approve_all": True}, {"model": "x"}, {"trusted_hosts": []}, {"strategy": "yolo"},
    {"temperature": 3}, {"temperature": True}, {"max_rounds": 500}, {"max_rounds": 0},
])
def test_profiles_cannot_express_anything_outside_the_limits(values):
    with pytest.raises(ValueError):
        ap.validate(values)


def test_promote_needs_evidence_and_rollback_returns(tmp_path):
    f = tmp_path / "p.json"
    assert ap.active(f) == ap.DEFAULT
    with pytest.raises(ValueError):
        ap.promote({"strategy": "team"}, {"accepted": False}, f)
    ap.promote({"tools": "lean"}, {"accepted": True}, f)
    ap.promote({"tools": "lean", "temperature": 0.2}, {"accepted": True}, f)
    assert ap.active(f)["temperature"] == 0.2
    assert ap.rollback(f) == 1 and ap.active(f)["tools"] == "lean" and ap.active(f)["temperature"] is None
    assert ap.rollback(f) == 0 and ap.active(f) == ap.DEFAULT


@pytest.mark.parametrize("text", ["{broken", "[]", '{"active":7,"known_good":0,"versions":[]}',
                                  '{"active":1,"known_good":0,"versions":[{"id":0,"values":{}},{"id":1,"values":{"approve_all":true}}]}'])
def test_damaged_or_tampered_profiles_fall_back_to_built_in(tmp_path, text):
    f = tmp_path / "p.json"
    f.write_text(text, encoding="utf-8")
    assert ap.active(f) == ap.DEFAULT


def _rows(passed, seconds=1.0, ram=1000):
    return [{"task": "t", "seed": i, "passed": p, "seconds": seconds, "peak_ram_mb": ram} for i, p in enumerate(passed)]


def test_gate_needs_a_real_gain_within_the_limits():
    base = _rows([True] * 4 + [False] * 8)
    better = [True] * 12
    assert ap.gate(base, _rows(better))["accepted"]
    assert not ap.gate(base, _rows([True] * 7 + [False] * 5))["accepted"]        # 3 wins could be luck
    assert "as long" in ap.gate(base, _rows(better, seconds=2.0))["reason"]
    assert "memory" in ap.gate(base, _rows(better, ram=1500))["reason"]
    assert not ap.gate(base, _rows(better)[:-1])["accepted"]                     # not the same runs


def _strategy(name, replies):
    seen = []

    def turn(bot, history, label=None):
        seen.append((bot.get("tools"), len(history), label))
        return replies[len(seen) - 1]
    out = ap.run_strategy(name, {"name": "b"}, [{"role": "user", "content": "do it"}], turn)
    return out, seen


def test_strategies_are_bounded_and_the_reviewer_cannot_write():
    assert _strategy("single", ["a"]) == ("a", [(None, 1, None)])
    assert _strategy("recheck", ["a", "b"])[0] == "b"
    out, seen = _strategy("team", ["a", "**OK** fine"])
    assert out == "a" and len(seen) == 2
    assert seen[1][0] == ap.READ_TOOLS and seen[1][1] == 1 and all(t in pc_tools._READ_ONLY for t in ap.READ_TOOLS)
    out, seen = _strategy("team", ["a", "FIX: wrong", "c"])
    assert out == "c" and len(seen) == 3


def test_repeating_an_action_after_a_change_runs_it_again(tmp_path, monkeypatch):
    monkeypatch.setattr(safety_gate, "gate", safety_gate.SafetyGate(tmp_path / "s.db", tmp_path / "undo"))
    f = tmp_path / "x.txt"

    def write(text):
        return pc_tools.run("write_file", {"path": str(f), "content": text}, approve=lambda _a: True, user_text="write it")
    write("one")
    assert "Cached receipt" in write("one")          # an accidental double call is still caught
    write("two")
    assert "Cached receipt" not in write("one") and f.read_text() == "one"


def test_refused_action_is_not_recorded_as_done():
    assert safety_gate.verify_tool_result("run_powershell", {}, "Blocked: offline.")[0] is False


def test_lean_tools_keep_builders_when_asked_for():
    names = {t["function"]["name"] for t in pc_tools.tools_for("rename my file", "lean")}
    assert "audit_website" not in names and {"read_file", "run_powershell"} <= names
    assert "audit_website" in {t["function"]["name"] for t in pc_tools.tools_for("build me a website", "lean")}


def test_benchmarks_give_the_gpu_back():
    import time

    import share_gpu

    stopped, free = [], iter([9000, 5000, 2000])
    with share_gpu.Yield(lambda: stopped.append(1), 3000, probe=lambda: next(free, 2000), every_s=0.01) as watch:
        time.sleep(0.3)
    assert watch.fired and stopped == [1]
    levels = iter([1000, 9500, 1000] + [9500] * 10)
    assert share_gpu.wait_for_room(9000, steady_s=6, probe=lambda: next(levels), sleep=lambda _s: None) == 15
    assert share_gpu.wait_for_room(9000, probe=lambda: None) == 0
