"""Buddy finds a working microphone, listens to new users, and switches to a model that can do the job."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

import audio_io
import brain
import microphones
import voiceprint
from core import settings


# ------------------------------------------------------------------ the voice filter
@pytest.fixture
def gate(tmp_path, monkeypatch):
    monkeypatch.setattr(voiceprint, "_PATH", tmp_path / "voiceprint.npz")
    g = voiceprint.VoiceGate()
    voices = {"me": np.eye(256, dtype=np.float32)[0], "tv": np.eye(256, dtype=np.float32)[1]}
    g.embed = lambda who: voices.get(who)
    return g


def test_a_new_user_is_heard_before_any_voice_was_learned(gate):
    assert gate.evaluate("me", said_wake=False)[0]
    assert gate.evaluate("too short", said_wake=False)[0]
    assert len(gate.samples) == 0                       # only the wake phrase teaches a voice


def test_other_voices_are_ignored_once_the_voice_is_learned(gate):
    for _ in range(3):
        assert gate.evaluate("me", said_wake=True)[0]
    assert gate.ready and gate.evaluate("me", said_wake=False)[0]
    assert not gate.evaluate("tv", said_wake=False)[0]
    gate.reset()
    assert gate.evaluate("tv", said_wake=False)[0]


# ------------------------------------------------------------------ choosing a microphone
APIS = [{"name": "MME", "default_input_device": 0}, {"name": "Windows WASAPI", "default_input_device": 2}]
DEVICES = [{"name": n, "hostapi": a, "max_input_channels": c} for n, a, c in
           [("Webcam", 0, 1), ("Headset", 1, 1), ("Webcam", 1, 1), ("Speakers", 1, 0), ("Stereo Mix (Realtek)", 1, 2)]]


@pytest.fixture
def devices(monkeypatch):
    monkeypatch.setattr(microphones.sd, "query_hostapis", lambda i=None: APIS if i is None else APIS[i])
    monkeypatch.setattr(microphones.sd, "query_devices", lambda i=None: DEVICES if i is None else DEVICES[i])


def test_only_real_microphones_are_offered_once(devices):
    assert [(m["name"], m["default"]) for m in microphones.available()] == [("Headset", False), ("Webcam", True)]
    assert microphones.pick("")["name"] == "Webcam" and microphones.pick("Headset")["index"] == 1
    assert microphones.pick("Unplugged one")["name"] == "Webcam"


def _hearing(levels, monkeypatch):
    """Fake microphones that each deliver a steady level, or refuse to open."""
    def open_stream(index, _rate, _block, callback):
        level = levels[DEVICES[index]["name"]]
        if level is None:
            raise OSError("in use")
        for _ in range(30):
            callback(np.full((512, 1), level, np.float32), 512, None, None)
        return SimpleNamespace(stop=lambda: None, close=lambda: None)
    monkeypatch.setattr(microphones, "open_stream", open_stream)


def test_the_microphone_that_hears_best_wins(devices, monkeypatch):
    _hearing({"Headset": 0.00001, "Webcam": 0.05}, monkeypatch)
    assert microphones.loudest(0)["name"] == "Webcam"
    assert microphones.loudest(0, skip="Webcam") is None
    _hearing({"Headset": 0.02, "Webcam": None}, monkeypatch)
    assert microphones.loudest(0)["name"] == "Headset"


@pytest.fixture
def listener(devices, monkeypatch):
    monkeypatch.setattr(settings.data, "microphone", "")
    monkeypatch.setattr(settings.data, "mic_enabled", True)
    monkeypatch.setattr(settings.data, "wake_word_required", False)
    monkeypatch.setattr(type(settings), "set", lambda self, k, v: setattr(self.data, k, v))
    said = []
    monkeypatch.setattr(audio_io.bus, "emit", lambda kind, value=None: said.append((kind, value)))
    lis = audio_io.Listener(SimpleNamespace(busy=False, playing=False), lambda _t: None)
    return lis, said


def _wait(condition):
    end = time.time() + 5
    while not condition() and time.time() < end:
        time.sleep(0.02)
    assert condition()


def test_automatic_leaves_a_dead_microphone_and_says_so(listener, monkeypatch):
    lis, said = listener
    _hearing({"Headset": 0.03, "Webcam": 0.00001}, monkeypatch)
    monkeypatch.setattr(microphones, "loudest", lambda seconds=0, skip="", real=microphones.loudest: real(0, skip))
    lis._open_stream()
    assert lis.mic_name == "Webcam"
    lis._silent_since -= 9
    assert "completely silent" in lis.why()
    lis._watch_microphone(time.monotonic(), 0.00001)
    _wait(lambda: lis.mic_name == "Headset" and not lis._mic_search)
    assert any("switched to Headset" in str(v) for _k, v in said)
    assert "just talk" in lis.why()


def test_a_working_or_chosen_microphone_is_left_alone(listener, monkeypatch):
    lis, _said = listener
    _hearing({"Headset": 0.03, "Webcam": 0.01}, monkeypatch)
    lis._open_stream()
    lis._silent_since -= 9
    lis._watch_microphone(time.monotonic(), 0.01)       # it hears something
    assert not lis._mic_search and lis.mic_name == "Webcam"
    settings.data.microphone = "Webcam"
    lis._silent_since -= 60
    lis._watch_microphone(time.monotonic(), 0.0)        # silent, but the user picked it
    assert not lis._mic_search


def test_a_microphone_that_cannot_open_falls_back_and_explains(listener, monkeypatch):
    lis, said = listener
    settings.data.microphone = "Gone"
    _hearing({"Headset": 0.03, "Webcam": 0.01}, monkeypatch)
    lis._open_stream()
    assert lis.mic_name == "Webcam" and any("Gone isn't available" in str(v) for _k, v in said)
    settings.data.mic_enabled = False
    assert lis.why() == "The microphone is turned off."


# ------------------------------------------------------------------ switching models by itself
MODELS = {"tiny:0.5b": (0.4, ["completion", "tools"]), "see-think:8b": (6.2, ["completion", "vision", "tools", "thinking"]),
          "see:8b": (6.1, ["completion", "vision", "tools"]), "see:3b": (3.2, ["completion", "vision"])}


@pytest.mark.parametrize("vram, fast, expected", [(16, False, "see:8b"), (6, False, "see:3b"), (0, False, "see:8b"), (0, True, None)])
def test_the_best_model_that_can_see_is_found(vram, fast, expected):
    from ollama_client import OllamaClient

    async def go():
        c = OllamaClient("http://127.0.0.1:9")

        async def models():
            return [{"name": n, "size": int(gb * 1e9)} for n, (gb, _c) in MODELS.items()]

        async def caps(name=None):
            return MODELS[name][1]

        c.list_models, c.model_capabilities = models, caps
        with patch("hw_setup.detect_specs", return_value=SimpleNamespace(vram_gb=vram)):
            return await c.find_model("vision", must_be_fast=fast)

    found = asyncio.run(go())
    assert (found or {}).get("name") == expected


def test_a_borrowed_model_is_given_back_unless_the_user_chose_another():
    b = SimpleNamespace(client=SimpleNamespace(model="tiny:0.5b"), _own_model=None, _borrowed="")
    found = {"name": "see:8b", "capabilities": ["vision"]}
    assert brain.Brain._borrow_model(b, found, "it can see") == ["vision"] and b.client.model == "see:8b"
    brain.Brain._return_model(b)
    assert b.client.model == "tiny:0.5b"
    brain.Brain._borrow_model(b, found, "it can see")
    b.client.model = "picked:4b"
    brain.Brain._return_model(b)
    assert b.client.model == "picked:4b"


@pytest.mark.parametrize("text", ["can you hear me?", "Why can't you hear me?", "is my mic working", "why is my mic not picking up input?",
                                  "hey buddy, can you hear me", "check my mic", "why aren't you hearing me"])
def test_questions_about_the_microphone_get_a_real_answer(text):
    assert brain.MIC_QUESTION.fullmatch(text)


@pytest.mark.parametrize("text", ["which mic should I buy?", "write a story about a microphone", "can you hear the difference between C and D?", "is it raining"])
def test_other_questions_go_to_the_model(text):
    assert not brain.MIC_QUESTION.fullmatch(text)


def test_the_first_model_is_the_best_installed_one_until_the_user_picks(monkeypatch):
    import pc_tools

    cfg = {}
    monkeypatch.delenv("JARVIS_MODEL", raising=False)
    monkeypatch.delenv("BUDDY_MODEL", raising=False)
    monkeypatch.setattr(pc_tools, "_routing_cfg", lambda: cfg)
    monkeypatch.setattr(pc_tools, "set_chat_model", lambda m: cfg.update(chat_model=m))
    monkeypatch.setattr("hw_setup.recommend_model", lambda _s: SimpleNamespace(chat_model="good:8b"))
    monkeypatch.setattr("hw_setup.detect_specs", lambda: None)
    monkeypatch.setattr(pc_tools, "installed_models", lambda: {"tiny:0.5b"})
    assert pc_tools.choose_first_model() == ""          # nothing is downloaded without asking
    monkeypatch.setattr(pc_tools, "installed_models", lambda: {"tiny:0.5b", "good:8b"})
    assert pc_tools.choose_first_model() == "good:8b"
    cfg["chat_model"] = "picked:1b"
    assert pc_tools.choose_first_model() == ""


def test_a_finished_reply_does_not_undo_a_model_change():
    from ollama_client import OllamaClient

    async def go():
        c = OllamaClient("http://127.0.0.1:9")
        c.model = "borrowed"
        reply = c.chat_stream([{"role": "user", "content": "hi"}])
        with patch("auto_runtime.ensure_ollama_healthy", return_value=(False, "")), patch("auto_runtime.prepare_for_model"):
            task = asyncio.ensure_future(reply.__anext__())
            await asyncio.sleep(0)
            c.model = "own"                             # the turn ended and the user's model was put back
            with pytest.raises(Exception):
                await task
        return c.model

    assert asyncio.run(go()) == "own"


@pytest.mark.parametrize("name, tiny", [("qwen2.5:0.5b", True), ("gemma3:270m", True), ("llama3.2:1b", True), ("qwen2.5:1.5b", False),
                                        ("qwen3-vl:8b-instruct", False), ("gpt-oss:20b", False), ("qwen3-coder:30b", False), ("mistral", False)])
def test_only_the_smallest_models_get_the_short_instructions(name, tiny):
    import hw_setup

    assert hw_setup.is_tiny_model(name) is tiny


@pytest.mark.parametrize("text, offered", [("Plan a cozy movie night for four friends.", False), ("Make a video of a cat", True), ("Is the clip done?", True),
                                           ("<context>\nActive window: funny video\n</context>\n\nWhat's 2 plus 2?", False)])
def test_the_video_tool_is_only_offered_when_video_came_up(text, offered):
    schemas = [{"function": {"name": "local_video"}}, {"function": {"name": "web_search"}}]
    names = [s["function"]["name"] for s in brain.tools_for([{"role": "system", "content": "video"}, {"role": "user", "content": text}], schemas)]
    assert ("local_video" in names) is offered and "web_search" in names


def test_opening_a_microphone_works_from_a_background_thread():
    """Windows needs COM on the thread. Runs against the real devices, and is skipped on a machine without a microphone."""
    import threading

    if not microphones.available():
        pytest.skip("no microphone")
    result = []

    def go():
        for mic in microphones.available():
            try:
                s = microphones.open_stream(mic["index"], 16000, 512, lambda *_: None)
                s.close()
                result.append("opened")
            except Exception as e:
                result.append(str(e))

    t = threading.Thread(target=go)
    t.start()
    t.join(20)
    assert not any("0x00000490" in r for r in result), result


def test_a_bare_file_name_goes_to_the_workspace_not_to_buddys_own_folder(monkeypatch, tmp_path):
    import asyncio
    from types import SimpleNamespace

    import actions_mcp
    import pc_tools

    monkeypatch.setattr(pc_tools, "DEFAULT_WORK_DIR", tmp_path)
    monkeypatch.setattr(actions_mcp, "_is_writable", lambda _p: True)
    monkeypatch.chdir(tmp_path.parent)
    out = asyncio.run(actions_mcp.ActionEngine.continue_or_edit_work(
        SimpleNamespace(), {"action": "write_file", "path": "groceries.txt", "content": "eggs"}))
    assert (tmp_path / "groceries.txt").read_text() == "eggs", out
    assert not (tmp_path.parent / "groceries.txt").exists()


def test_agents_use_buddys_model_until_the_user_picks_one_for_them():
    from types import SimpleNamespace

    import workspace_ui as ui

    bots = [{"model": ui.LLM.model}, {"model": ui.LLM.model, "model_picked": True}, {"model": "other:3b"}]
    window = SimpleNamespace(_personas=lambda: bots, _save_all=lambda: None, _update_header=lambda: None)
    ui.WorkspaceWindow._first_model_chosen(window, "good:8b")
    assert [b["model"] for b in bots] == ["good:8b", ui.LLM.model, "other:3b"]


@pytest.mark.parametrize("raw", ["workspace/a.txt", "/workspace/a.txt", "~/workspace/a.txt", "my workspace\\a.txt", "a.txt", '"./workspace/a.txt"'])
def test_guessed_workspace_paths_go_to_the_real_workspace(raw):
    import pc_tools

    assert pc_tools._path(raw) == pc_tools.DEFAULT_WORK_DIR / "a.txt"
    assert pc_tools._path("workspace_notes/a.txt") == pc_tools.DEFAULT_WORK_DIR / "workspace_notes" / "a.txt"


@pytest.mark.parametrize("result, failed", [
    ("Writing to C:\\workspace\\a.txt isn't allowed, so nothing was saved. Use just the file name", True), ("Which file? I couldn't work it out", True),
    ("Tool error: disk full", True), ("Unknown tool 'x'.", True), ("Wrote C:\\a.txt (15 chars). Backup saved as .jarvis.bak.", False),
    ("Verified 15 characters written to C:\\a.txt.", False), ("", False)])
def test_failed_actions_are_recognised(result, failed):
    assert bool(brain.TOOL_FAILED.match(result)) is failed
    assert brain.claims_action("Done: Created groceries2.txt in your folder.")


@pytest.mark.parametrize("content, said, want", [
    ("milk\neegs\nbread", "three lines: milk, eggs, bread", "milk\neggs\nbread"), ("apples\neeggs", "apples, eggs", "apples\neggs"),
    ("a list\neegs", "write a list", "a list\neegs"),                      # the user never said eggs
    ("eggs\neels", "eggs, bread", "eggs\neels"), ("x\noozes", "a poem about dozes", "x\noozes"), ("typo:\neegs", "write eegs, not eggs", "typo:\neegs")])
def test_a_miscopied_word_gets_the_users_spelling(content, said, want):
    import pc_tools

    assert pc_tools.fix_copied_words(content, said) == want


def test_adding_to_a_file_keeps_its_words(tmp_path):
    import pc_tools

    f = tmp_path / "g.txt"
    f.write_text("milk\neggs\nbread", encoding="utf-8")
    source = pc_tools.text_to_copy({"path": str(f)}, "add butter")
    assert pc_tools.fix_copied_words("milk\neegs\nbread\nbutter", source) == "milk\neggs\nbread\nbutter"
