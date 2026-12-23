"""The assistant is called Buddy everywhere, and nothing saved under the old name gets lost."""
from __future__ import annotations

import config
import memory_engine
from audio_io import wake_pattern


def test_name_and_wake_phrase():
    assert config.ASSISTANT_NAME == "Buddy" and config.AUDIO.wake_word == "hey buddy"
    wake = wake_pattern(config.AUDIO.wake_word)
    assert wake.match("Hey, Buddy, check the weather") and not wake.match("Buddy check the weather")
    assert not wake.match("Hey Billy check the weather")


def test_files_saved_under_the_old_name_stay_in_use(tmp_path, monkeypatch):
    monkeypatch.setattr(config.Path, "home", lambda: tmp_path)
    assert config.documents_dir() == tmp_path / "Documents" / "Buddy"
    (tmp_path / "Documents" / "JARVIS").mkdir(parents=True)
    assert config.documents_dir().name == "JARVIS"
    (tmp_path / "Documents" / "Buddy").mkdir()
    assert config.documents_dir().name == "Buddy"


def test_settings_accept_both_spellings(monkeypatch):
    monkeypatch.setenv("JARVIS_SOME_TEST", "old")
    assert config._env("SOME_TEST", "") == "old"
    monkeypatch.setenv("BUDDY_SOME_TEST", "new")
    assert config._env("SOME_TEST", "") == "new"


def test_old_and_new_transcripts_are_both_recognised():
    assert memory_engine.CHAT_LOG.search("hi | JARVIS: hello") and memory_engine.CHAT_LOG.search("hi | Buddy: hello")


def test_a_saved_chat_list_is_renamed(monkeypatch):
    import workspace_ui as ui

    saved = [{"id": ui.JARVIS_ID, "name": "JARVIS", "messages": [{"role": "user", "content": "hi"}]},
             {"id": "decision-helper", "name": "Decision Helper", "instructions": "the user can ask JARVIS to research them."},
             {"id": "mine", "name": "JARVIS"}]
    monkeypatch.setattr(ui, "_load_json", lambda *_a: saved)
    bots = ui.WorkspaceWindow._load_bots(None)
    assert bots[0]["name"] == "Buddy" and bots[0]["messages"] and "ask Buddy to" in bots[1]["instructions"]
    assert bots[2]["name"] == "JARVIS"      # a name the user chose is theirs
