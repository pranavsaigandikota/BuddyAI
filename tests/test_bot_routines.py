import asyncio
import json
from types import SimpleNamespace


def test_bot_routine_runs_once_with_assigned_bot(tmp_path, monkeypatch):
    import routines

    monkeypatch.setattr(routines, "STORE", tmp_path / "routines.json")
    (tmp_path / "routines.json").write_text("[]", encoding="utf-8")
    swarm = SimpleNamespace(jobs={})
    notices = []
    scheduler = routines.Scheduler(swarm, None, lambda *args: notices.append(args))
    monkeypatch.setattr(scheduler, "_track", lambda *args: None)
    assert "saved" in scheduler.create("Daily report", "Review notes", "daily at 8:30", kind="task", bot_id="bot-1")
    calls = []
    async def scenario():
        gate = asyncio.Event()
        async def runner(bot_id, name, goal):
            calls.append((bot_id, name, goal))
            await gate.wait()
            return {"status": "completed", "text": "Report ready"}
        scheduler.bot_runner = runner
        assert "started" in scheduler.run_now("Daily report")
        assert "already running" in scheduler.run_now("Daily report")
        await asyncio.sleep(0)
        assert calls == [("bot-1", "Daily report", "Review notes")]
        gate.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    asyncio.run(scenario())
    assert scheduler.find("Daily report").last_result == "Report ready"
    assert json.loads(routines.STORE.read_text(encoding="utf-8"))[0]["bot_id"] == "bot-1"
    assert not notices


def test_bot_routine_waits_for_workspace(tmp_path, monkeypatch):
    import routines

    monkeypatch.setattr(routines, "STORE", tmp_path / "routines.json")
    routines.STORE.write_text("[]", encoding="utf-8")
    scheduler = routines.Scheduler(SimpleNamespace(jobs={}), None, lambda *args: None)
    scheduler.create("Report", "Check notes", "daily at 8:30", kind="task", bot_id="bot-1")
    assert "open the Buddy workspace" in scheduler.run_now("Report")
    assert scheduler.find("Report").last_status == "waiting for workspace"
    assert not scheduler.running
