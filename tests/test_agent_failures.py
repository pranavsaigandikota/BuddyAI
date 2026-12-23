"""How the chat agent loop behaves when the model, Ollama or the disk misbehaves. A scripted model stands in for Ollama."""
import errno
from pathlib import Path

import pytest

pytest.importorskip("PyQt6")
import agent_profile  # noqa: E402
import cloud_brain  # noqa: E402
import pc_tools  # noqa: E402
import workspace_ui  # noqa: E402


class _Signal:
    def __init__(self):
        self.sent = []

    def emit(self, *a):
        self.sent.append(a)


class _Host:
    jarvis = None

    def __init__(self):
        self.stream_started, self.stream_chunk, self.stream_finished = _Signal(), _Signal(), _Signal()
        self.cancel = set()

    def _approved(self, *_a):
        return "once"


def _say(text, reason="stop"):
    return [{"message": {"content": text}, "done": True, "done_reason": reason}]


def _call(name, **args):
    return [{"message": {"content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]}}]


@pytest.fixture
def play(monkeypatch):
    """play(user text, replies, on_round) returns (answer, request bodies). The last reply repeats for ever."""
    monkeypatch.setattr(pc_tools, "_ollama", lambda path, *_a, **_k: {"capabilities": ["completion", "tools"], "models": []})
    monkeypatch.setattr(pc_tools, "enforce_vram_budget", lambda *_a: None)

    def go(text, replies, on_round=lambda host, n: None, **profile):
        bodies, host = [], _Host()

        def stream(body, _cloud):
            bodies.append({**body, "messages": list(body["messages"])})
            on_round(host, len(bodies))
            reply = replies[min(len(bodies), len(replies)) - 1]
            if isinstance(reply, Exception):
                raise reply
            yield from reply

        monkeypatch.setattr(cloud_brain, "chat_stream", stream)
        bot = {"id": "b", "name": "Buddy", "model": "fake:3b", "pc_access": True}
        out = workspace_ui.WorkspaceWindow._stream_once(host, "k", bot, "", [{"role": "user", "content": text}], [], None, False,
                                                        None, agent_profile.validate(profile))
        assert host.stream_finished.sent, "the chat must always be released"
        return out, bodies
    return go


def test_a_model_that_loops_on_tools_is_stopped(play, tmp_path):
    _out, bodies = play("look", [_call("list_folder", path=str(tmp_path))], max_rounds=4)
    assert len(bodies) <= 6 and "tools" not in bodies[-1]


def test_a_repeated_action_runs_once(play, tmp_path, monkeypatch):
    runs = []
    monkeypatch.setattr(pc_tools, "run", lambda name, args, **_k: runs.append(name) or "Verified.")
    play("write it", [_call("write_file", path=str(tmp_path / "a.txt"), content="x")], max_rounds=4)
    assert runs == ["write_file"]


@pytest.mark.parametrize("bad", [_call("no_such_tool", x=1), _call("read_file"), _call("read_file", path=["x"]),
                                 [{"message": {"tool_calls": [{"function": {"name": "read_file", "arguments": "{broken"}}]}}],
                                 _call("write_file", path=["x"], content=3),
                                 [{"message": {"tool_calls": [{"function": {"name": "read_file", "arguments": "[1]"}}]}}],
                                 [{"message": {"tool_calls": [{}]}}]])
def test_malformed_tool_calls_do_not_end_the_task(play, bad):
    out, bodies = play("hello", [bad, _say("Recovered.")])
    assert "Recovered." in out and bodies[-1]["messages"][-1]["role"] == "tool"


def test_cancel_during_a_reply_stops_before_the_next_action(play, tmp_path):
    target = tmp_path / "a.txt"
    out, bodies = play("write it", [_call("write_file", path=str(target), content="x")], on_round=lambda host, _n: host.cancel.add("k"))
    assert len(bodies) == 1 and not target.exists() and "Stopped" in out


@pytest.mark.parametrize("error", [ConnectionError("Ollama is not running"), RuntimeError("model 'fake:3b' not found"), TimeoutError("timed out")])
def test_errors_from_ollama_are_shown_and_release_the_chat(play, error):
    out, _ = play("hello", [error])
    assert str(error) in out


def test_empty_replies_get_one_final_try(play):
    out, bodies = play("hello", [_say("")])
    assert len(bodies) == 2 and "no final answer" in out


def test_long_replies_are_limited_and_say_so(play):
    out, bodies = play("hello", [_say("blah " * 50, "length")])
    assert bodies[0]["options"]["num_predict"] == 2048 and "length limit" in out


def test_one_nudge_when_the_model_ignores_an_existing_file(play, tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("port 4100", encoding="utf-8")
    out, bodies = play(f"Which port is in {f}?", [_say("I can't open files."), _call("read_file", path=str(f)), _say("4100")])
    assert "4100" in out and "can't open" not in out and len(bodies) == 3
    _out, bodies = play(f"Which port is in {f}?", [_say("I can't open files.")])
    assert len(bodies) == 2
    _out, bodies = play("Tell me a joke", [_say("No.")])
    assert len(bodies) == 1


def test_a_full_disk_keeps_the_old_file(tmp_path, monkeypatch):
    f = tmp_path / "a.txt"
    f.write_text("precious", encoding="utf-8")
    real = Path.write_text

    def full(self, text, *a, **k):
        if self in (f, tmp_path / "new.txt"):
            self.write_bytes(b"pre")
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(self, text, *a, **k)

    monkeypatch.setattr(Path, "write_text", full)
    ok = {"approve": lambda _a: True, "user_text": "write"}
    assert "No space left" in pc_tools.run("write_file", {"path": str(f), "content": "longer text"}, **ok)
    pc_tools.run("write_file", {"path": str(tmp_path / "new.txt"), "content": "longer text"}, **ok)
    assert f.read_bytes() == b"precious" and not (tmp_path / "new.txt").exists()
