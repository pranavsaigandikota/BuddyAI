"""Self-fitting: a crashed or crawling engine is noticed, moved, compared and put back, without fooling itself."""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import auto_runtime
import cloud_brain
import fit
import ollama_client

RESET = "read tcp 127.0.0.1:1->127.0.0.1:2: wsarecv: An existing connection was forcibly closed by the remote host."


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def make(room=None, at=None):
    clock, notes = Clock(), []
    f = fit.Fitter(room=lambda _m: room or {"need": 6, "gpu": 1, "ram": 30}, placement=lambda _m: at or {"size": 6, "gpu": 1},
                   record=lambda *a: notes.append(a), clock=clock, tested=lambda _m: {})
    return f, clock, notes


def reply(tok_s, n=50):
    return {"done": True, "eval_count": n, "eval_duration": int(n / tok_s * 1e9)}


def test_a_crash_on_a_full_card_moves_the_model_at_once_and_only_for_a_while():
    f, clock, notes = make()
    assert f.options("m:8b") == {}
    assert f.failed("m:8b", RESET)
    assert f.options("m:8b") == {"num_gpu": 0} and f.options("other") == {}
    assert notes[0][0] == "fit_cpu" and f.report()
    clock.now += fit.TRIAL_S
    assert f.options("m:8b") == {"num_gpu": 0}      # still full, so going back would only fail again
    f._room = lambda _m: {"need": 6, "gpu": 14, "ram": 30}
    clock.now += fit.TRIAL_S
    assert f.options("m:8b") == {} and not f.report()


def test_a_crash_with_room_to_spare_is_retried_the_normal_way_first():
    f, _clock, _notes = make(room={"need": 6, "gpu": 14, "ram": 30})
    assert f.failed("m", RESET) and f.options("m") == {}
    assert f.failed("m", RESET) and f.options("m") == {"num_gpu": 0}


@pytest.mark.parametrize("room", [{"need": 6, "gpu": 14, "ram": 30}, {"need": 6, "gpu": 1, "ram": 30}])
def test_dropped_connections_are_not_mistaken_for_crashes(room):
    f, clock, notes = make(room=room)
    f.finished("m", {**reply(100), "load_duration": 4_000_000_000})
    for _ in range(5):                              # Ollama reused a closed connection; the model stayed in memory
        clock.now += 20
        assert f.failed("m", RESET) and f.options("m") == {}
        f.finished("m", {**reply(100, n=3), "load_duration": 10_000_000})
    assert notes == [] and not f.report()


def test_an_engine_that_really_restarts_twice_is_still_moved():
    f, clock, notes = make()
    f.finished("m", {**reply(100), "load_duration": 4_000_000_000})
    assert f.failed("m", RESET) and f.options("m") == {}
    f.finished("m", {**reply(100), "load_duration": 4_000_000_000})     # it had to load again: a real crash
    clock.now += 20
    assert f.failed("m", RESET) and f.options("m") == {"num_gpu": 0} and notes[0][0] == "fit_cpu"


def test_it_does_not_move_a_model_that_would_not_fit_in_memory():
    f, _clock, notes = make(room={"need": 14, "gpu": 1, "ram": 6})
    assert not f.failed("big", RESET)
    assert f.options("big") == {} and notes[0][0] == "fit_no_room" and notes[0][2] is False


def test_it_still_recovers_when_free_memory_cannot_be_read():
    def broken(_m):
        raise TimeoutError("timed out")

    f = fit.Fitter(room=broken, placement=lambda _m: {}, record=lambda *_a: None, clock=Clock(), tested=lambda _m: {})
    assert f.failed("m", RESET) and f.failed("m", RESET) and f.options("m") == {"num_gpu": 0}


def test_it_stops_retrying_when_the_plain_placement_crashes_too():
    f, _clock, _notes = make()
    assert f.failed("m", RESET)
    assert not f.failed("m", RESET)


@pytest.mark.parametrize("text", ["invalid tool call arguments", "model 'x' not found", "error parsing tool call", ""])
def test_a_request_problem_is_not_blamed_on_the_engine(text):
    f, _clock, _notes = make()
    assert not f.failed("m", text) and f.options("m") == {}


def test_a_crawling_model_is_compared_and_the_faster_placement_stays():
    f, _clock, _notes = make()
    f.finished("m", reply(1.6), {})
    assert f.options("m") == {"num_gpu": 0}
    f.finished("m", reply(13), {"num_gpu": 0})
    assert f.options("m") == {"num_gpu": 0}


def test_it_goes_back_when_the_switch_did_not_help_and_does_not_flap():
    f, _clock, notes = make()
    f.finished("m", reply(4), {})
    f.finished("m", reply(4.1), {"num_gpu": 0})
    assert f.options("m") == {} and notes[-1][0] == "fit_back"
    f.finished("m", reply(4), {})
    assert f.options("m") == {}


def test_slow_but_fully_on_the_card_or_too_short_to_judge_changes_nothing():
    f, _clock, _notes = make(at={"size": 6, "gpu": 6})
    f.finished("m", reply(2), {})
    assert f.options("m") == {}
    g, _clock, _notes = make()
    g.finished("m", reply(1, n=3), {})
    assert g.options("m") == {}


def test_a_placement_the_caller_chose_is_kept():
    f, _clock, _notes = make()
    f.failed("m", RESET)
    assert f.apply({"model": "m", "options": {"num_gpu": 20}})["options"] == {"num_gpu": 20}
    body = {"model": "m", "options": {"num_ctx": 4096}}
    assert f.apply(body)["options"] == {"num_ctx": 4096, "num_gpu": 0} and body["options"] == {"num_ctx": 4096}


def test_the_setup_that_won_the_check_is_the_one_that_runs(monkeypatch):
    import pc_tools

    monkeypatch.setattr(pc_tools, "_routing_cfg", lambda: {"fit_test": {"model": "big:20b", "placement": "cpu", "think": "low"}})
    f = fit.Fitter()
    assert f.options("big:20b") == {"num_gpu": 0} and f.options("other:8b") == {}
    assert f.report() == []                 # chosen on purpose, so not a repair


def test_a_measurement_is_never_moved_behind_its_back():
    f, _clock, _notes = make()
    f.pin("m", {})
    f.finished("m", reply(1), {})
    assert not f.failed("m", RESET) and f.options("m") == {}
    f.pin("m", {"num_gpu": 0})
    assert f.options("m") == {"num_gpu": 0}
    f.pin("m", None)
    assert f.options("m") == {}


# ------------------------------------------------------------------ the whole path, against an engine that crashes on the card
@pytest.fixture
def crashing_engine(monkeypatch):
    seen = []

    class Engine(BaseHTTPRequestHandler):
        mode = "http"

        def log_message(self, *_a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(body["options"].get("num_gpu"))
            on_card = body["options"].get("num_gpu") != 0
            crash = json.dumps({"error": RESET}).encode()
            good = b'{"message":{"content":"Hello"}}\n' + json.dumps(reply(13)).encode()
            self.send_response(500 if on_card and self.mode == "http" else 200)
            self.end_headers()
            words = b'{"message":{"content":"Hel"}}\n' if self.mode == "midway" else b""
            self.wfile.write((words + crash if on_card else good) + b"\n")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Engine)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    f, _clock, _notes = make()
    monkeypatch.setattr(fit, "fitter", f)
    monkeypatch.setattr(ollama_client, "fitter", f)
    host = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(cloud_brain, "LLM", type("L", (), {"host": host}))
    yield Engine, seen, host
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("mode", ["http", "stream"])
def test_workspace_reply_survives_an_engine_crash(crashing_engine, mode):
    engine, seen, _host = crashing_engine
    engine.mode = mode
    text = "".join((c.get("message") or {}).get("content", "") for c in cloud_brain._local_stream({"model": "m", "messages": [], "options": {}}))
    assert text == "Hello" and seen == [None, 0]


def test_a_crash_halfway_is_reported_not_repeated(crashing_engine):
    engine, seen, _host = crashing_engine
    engine.mode = "midway"
    with pytest.raises(cloud_brain.ReplyError):
        list(cloud_brain._local_stream({"model": "m", "messages": [], "options": {}}))
    assert seen == [None]


@pytest.mark.parametrize("mode", ["http", "stream"])
def test_voice_reply_survives_an_engine_crash(crashing_engine, mode, monkeypatch):
    engine, seen, host = crashing_engine
    engine.mode = mode
    monkeypatch.setattr(auto_runtime, "prepare_for_model", lambda *_a, **_k: None)
    monkeypatch.setattr(cloud_brain, "active", lambda: False)

    async def go():
        client = ollama_client.OllamaClient(host)
        client.model = "m"
        return "".join([(c.get("message") or {}).get("content", "") async for c in client.chat_stream([{"role": "user", "content": "hi"}])])

    assert asyncio.run(go()) == "Hello" and seen == [None, 0]


# ------------------------------------------------------------------ choosing between tested setups
def setup(name, passed, median, n=20):
    return {"name": name, "median_s": median, "runs": [{"task": i, "seed": 0, "passed": i < passed} for i in range(n)]}


def test_accuracy_wins_and_speed_breaks_near_ties():
    assert fit.choose([setup("small", 9, 2), setup("big", 18, 12)])[0]["name"] == "big"
    assert fit.choose([setup("small", 18, 2), setup("big", 18, 12)])[0]["name"] == "small"
    assert fit.choose([setup("small", 9, 2), setup("big", 18, 90)])[0]["name"] == "small"
    assert fit.choose([setup("small", 0, 2)])[0] is None


def test_a_result_is_only_trusted_on_the_setup_it_was_measured_on(monkeypatch):
    now = {"model": "abc", "Ollama": "0.40.25", "graphics driver": "621", "graphics card": "X", "memory": "16 GB"}
    monkeypatch.setattr(fit, "fingerprint", lambda _m: dict(now))
    record = {"model": "m", "fingerprint": dict(now)}
    assert fit.changed(None) == [] and fit.changed(record) == []
    now["Ollama"] = "0.41.0"
    assert fit.changed(record) == ["Ollama changed from 0.40.25 to 0.41.0"]
    now["model"] = ""
    assert fit.changed(record) == ["m is no longer installed"]


def test_setups_that_cannot_work_are_left_out_with_the_reason():
    import sys

    sys.path.insert(0, str(fit.__file__).rsplit("fit.py", 1)[0] + "scripts")
    import fit_check

    keep, skipped = fit_check._setups(["big"], ["auto", "cpu"], lambda _m: {"need": 14, "gpu": 4, "ram": 11})
    assert keep == [("big", "auto")] and "needs 14.0 GB" in skipped[0]
    keep, skipped = fit_check._setups(["m"], ["auto", "cpu"], lambda _m: {"need": 3, "gpu": 0.2, "ram": 11})
    assert keep == [("m", "cpu")] and "same as cpu" in skipped[0]


def test_spoken_report_says_what_was_fixed_and_what_needs_you():
    down = auto_runtime.spoken_report({"ollama_ok": False, "ok": False}, "m")
    assert "isn't running" in down
    good = auto_runtime.spoken_report({"ollama_ok": True, "ok": True, "actions_taken": ["Started Ollama"], "warnings": []}, "m")
    assert "I fixed this: Started Ollama." in good and "Everything checks out." in good
    assert "2 things need attention" in auto_runtime.spoken_report({"ollama_ok": True, "ok": True, "warnings": ["a.", "b."]}, "m")
