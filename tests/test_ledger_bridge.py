"""Tests for Buddy's LEDGER integration (staged tools, human approval, and OllamaLedgerModels)."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from orchestrator.ledger_bridge import BuddyLedgerRuntime, build_buddy_ledger_tools
from orchestrator.ledger_core import IRREVERSIBLE, READ, REVERSIBLE, Ledger


def test_buddy_ledger_tools_stage_commit_and_discard(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    target = work / "hello.txt"

    tools = build_buddy_ledger_tools(work_root=work)
    by_name = {t.name: t for t in tools}
    assert by_name["read_file"].kind == READ
    assert by_name["write_file"].kind == REVERSIBLE
    assert by_name["edit_file"].kind == REVERSIBLE
    assert by_name["move_path"].kind == REVERSIBLE
    assert by_name["delete_path"].kind == IRREVERSIBLE
    assert by_name["run_powershell"].kind == IRREVERSIBLE

    # Stage a write: real target file MUST NOT exist before PASS!
    with patch("orchestrator.ledger_bridge.LEDGER_STAGE_DIR", tmp_path / "staging"):
        lg = Ledger(str(tmp_path / "ledger.db"), tools, judge=None)
        status, aid = lg.submit("worker", "create note", "write_file", {"path": "hello.txt", "content": "hi buddy"})
        assert status == "queued"
        assert not target.exists()

        # Approve -> commits cleanly
        assert lg.approve(aid) is True
        assert target.read_text(encoding="utf-8") == "hi buddy"

        # Stage an edit, then reject -> original content preserved
        status2, aid2 = lg.submit(
            "worker", "edit note", "edit_file",
            {"path": "hello.txt", "old_text": "buddy", "new_text": "world"},
        )
        assert status2 == "queued"
        assert target.read_text(encoding="utf-8") == "hi buddy"
        lg.reject(aid2)
        assert target.read_text(encoding="utf-8") == "hi buddy"


def test_ledger_runtime_flag_and_human_queue(tmp_path: Path):
    rt = BuddyLedgerRuntime(db_path=tmp_path / "rt_ledger.db")
    assert rt.is_enabled() is False
    with patch.dict("os.environ", {"JARVIS_LEDGER": "1"}):
        assert rt.is_enabled() is True
    stats = rt.stats()
    assert stats["pending_human"] == 0
