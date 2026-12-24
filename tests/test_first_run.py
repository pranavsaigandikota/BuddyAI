"""What a new user meets first. A mistake here closed Buddy on the very first click."""
from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_no_code_uses_a_name_that_does_not_exist():
    pytest.importorskip("pyflakes")
    files = subprocess.run(["git", "ls-files", "*.py"], cwd=ROOT, capture_output=True, text=True).stdout.split("\n")
    files = [f for f in files if f and not f.startswith("skills/")]
    if not files:
        pytest.skip("needs a Git checkout")
    out = subprocess.run([sys.executable, "-m", "pyflakes", *files], cwd=ROOT, capture_output=True, text=True).stdout
    assert [line for line in out.splitlines() if "undefined name" in line] == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Workspace UI")
def test_welcome_benchmark_and_health_popups_open(monkeypatch):
    from PyQt6.QtWidgets import QApplication, QDialog, QPushButton
    import auto_runtime
    import hw_setup
    import modes
    import workspace_ui as workspace

    app = QApplication.instance() or QApplication([])
    opened = []

    def click_through(dialog):
        opened.append(dialog.windowTitle())
        dialog.show()
        for _ in range(5):
            app.processEvents()
        button = next(b for text in ("Continue", "Skip", "Close") for b in dialog.findChildren(QPushButton) if b.text() == text)
        button.click()
        return 1

    monkeypatch.setattr(QDialog, "exec", click_through)
    monkeypatch.setattr(hw_setup, "run_install_benchmark", lambda **_k: {"mode": "hardware", "measured_tier": "mid", "tokens_per_sec": 10.0})
    monkeypatch.setattr(modes.mode_manager, "set_mode", lambda _m: (True, ""))
    monkeypatch.setattr(modes.mode_manager, "wizard_done", lambda: False)
    monkeypatch.setattr(workspace.pc_tools, "setup_prompt_shown", lambda: False)
    monkeypatch.setattr(workspace.pc_tools, "mark_setup_prompt_shown", lambda: None)
    monkeypatch.setattr(workspace.pc_tools, "installed_models", lambda: set())
    with (
        patch.object(workspace, "list_chat_models", return_value=[]),
        patch.object(workspace.WorkspaceWindow, "_check_ollama"),
        patch.object(workspace.resource_monitor.monitor, "subscribe"),
        patch.object(workspace.resource_monitor.monitor, "start"),
        patch.object(workspace.instant, "warm"),
    ):
        with patch.object(workspace.WorkspaceWindow, "_maybe_show_setup_dialog"):    # it also opens by itself after a moment
            window = workspace.WorkspaceWindow()
        try:
            window._maybe_show_setup_dialog()
            assert opened == ["Welcome to BuddyAI — Choose Setup Mode", "Buddy Hardware Benchmark & Model Setup"]
            # The button on that popup: it must really switch the model, for every bot.
            chosen = []
            monkeypatch.setattr(workspace.pc_tools, "set_chat_model", chosen.append)
            monkeypatch.setattr(workspace.pc_tools, "set_routing_setting", lambda *_a: None)
            monkeypatch.setattr(workspace, "_save_json", lambda *_a: None)
            window._apply_chat_model("some-model:4b", "think:8b", "code:7b")
            assert chosen == ["some-model:4b"] and all(b["model"] == "some-model:4b" for b in window.bots)
            with patch.object(workspace.threading, "Thread"):       # the check itself is tested elsewhere
                window._run_health_check_dialog()
            assert opened[-1] == "Buddy AI Health Check & Auto-Fix"
        finally:
            window.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows app")
def test_an_unhandled_error_is_logged_and_does_not_close_buddy(monkeypatch, caplog):
    import main

    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    main.keep_running_after_errors()
    assert sys.excepthook is not sys.__excepthook__     # with the default hook, PyQt6 aborts the process
    try:
        raise ValueError("broken button")
    except ValueError as e:
        sys.excepthook(type(e), e, e.__traceback__)
    assert "broken button" in caplog.text


def test_a_two_token_reply_does_not_become_a_speed_record(tmp_path):
    from auto_runtime import spoken_report
    from ollama_client import _speed

    assert _speed(2, 0.000003) == 0.0 and _speed(100, 2.0) == 50.0
    with patch("auto_runtime.ledger.get_stats", return_value=[{"avg_tok_s": 650070.0}]):
        assert "tokens a second" not in spoken_report({"ollama_ok": True, "ok": True}, "m")
