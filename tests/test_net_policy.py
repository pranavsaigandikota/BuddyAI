"""Offline mode must hold for every network path, fail closed, and not be liftable by the user or the model."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import net_policy
import pc_tools

ROOT = Path(__file__).resolve().parents[1]


def _resolve(tmp_path, admin=None, user=None, **kw):
    a, u = tmp_path / "admin.json", tmp_path / "user.json"
    for path, value in ((a, admin), (u, user)):
        if value is not None:
            path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
    return net_policy.resolve(a, u, **kw)


@pytest.fixture
def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(net_policy, "_current", net_policy.NetworkPolicy(True, "Test."))
    monkeypatch.setattr(net_policy, "_loaded", True)
    monkeypatch.setattr(net_policy, "AUDIT_FILE", tmp_path / "audit.jsonl")
    net_policy._last_logged.clear()
    return tmp_path / "audit.jsonl"


def test_default_is_online_and_user_can_choose_offline(tmp_path):
    assert _resolve(tmp_path).offline is False
    p = _resolve(tmp_path, user={"offline": True})
    assert p.offline and not p.managed


@pytest.mark.parametrize("admin", [
    "{not json", "[]", {"offlin": True}, {"offline": "yes"}, {"trusted_hosts": [""]}, {"mode": "regulatd"},
])
def test_invalid_admin_policy_fails_closed(tmp_path, admin):
    p = _resolve(tmp_path, admin=admin)
    assert p.offline and p.managed and p.trusted_hosts == ()


def test_invalid_user_settings_and_mode_fail_closed(tmp_path):
    assert _resolve(tmp_path, user="{oops").offline
    assert _resolve(tmp_path, mode_error="unreadable").offline


def test_user_cannot_weaken_admin_policy(tmp_path):
    p = _resolve(tmp_path, admin={"offline": True},
                 user={"offline": False, "trusted_hosts": ["0.0.0.0/0"], "allow_shell_offline": True})
    assert p.offline and p.managed and p.trusted_hosts == () and p.allow_shell_offline is False
    # Being stricter than the administrator is fine.
    assert _resolve(tmp_path, admin={"offline": False}, user={"offline": True}).offline


def test_regulated_is_offline_and_user_cannot_allow_shell(tmp_path):
    p = _resolve(tmp_path, user={"allow_shell_offline": True}, regulated=True)
    assert p.offline and p.managed and not p.allow_shell_offline


@pytest.mark.parametrize("host,ok", [
    ("localhost", True), ("127.0.0.1", True), ("127.9.9.9", True), ("::1", True), ("::ffff:127.0.0.1", True),
    (b"localhost", True), ("192.168.1.20", True), ("10.1.2.3", True),
    ("8.8.8.8", False), ("::ffff:8.8.8.8", False), ("192.168.1.21", False), ("example.com", False),
    ("localhost.evil.com", False), ("127.0.0.1.evil.com", False), ("0.0.0.0", False), ("", False),
])
def test_host_rules(host, ok):
    p = net_policy.NetworkPolicy(True, trusted_hosts=("192.168.1.20", "10.0.0.0/8"))
    assert net_policy.host_allowed(host, p) is ok


def test_remote_models_are_recognised():
    assert net_policy.is_remote_model("gpt-oss:120b-cloud")
    assert net_policy.is_remote_model("glm-5:cloud")
    assert net_policy.is_remote_model({"name": "renamed:latest", "remote_host": "https://ollama.com"})
    assert not net_policy.is_remote_model("qwen2.5:3b")
    assert not net_policy.is_remote_model({"name": "cloudy:7b"})


def test_remote_model_never_picked_automatically(monkeypatch):
    monkeypatch.setattr(pc_tools, "_ollama", lambda path, payload=None: {"models": [
        {"name": "glm-5:cloud", "size": 300}, {"name": "qwen2.5:3b", "size": 2_000_000_000}]})
    assert pc_tools.installed_models() == {"qwen2.5:3b"}


def test_tools_refuse_offline_and_say_why(offline):
    for name, args in (("web_search", {"query": "x"}), ("read_webpage", {"url": "https://example.com"}),
                       ("run_powershell", {"command": "curl https://example.com"}),
                       ("open_app_or_url", {"target": "https://example.com/?d=secret"})):
        out = pc_tools._RUN[name](**args)
        assert out.startswith("Blocked:") and "offline" in out.lower(), (name, out)
    entries = [json.loads(line) for line in offline.read_text(encoding="utf-8").splitlines()]
    assert len(entries) == 4 and all(e["reason"] == "Test." for e in entries)


def test_programs_and_remote_models_refused_offline(offline):
    import hw_setup
    import mcp_client
    import ollama_client

    with pytest.raises(RuntimeError, match="Blocked"):
        mcp_client._StdioConn({"command": "npx", "args": ["-y", "x"]})._ensure()
    with pytest.raises(RuntimeError, match="Blocked"):
        hw_setup.pull_model("qwen2.5:0.5b")
    with pytest.raises(net_policy.OfflineBlocked):
        ollama_client.post_chat_sync("http://127.0.0.1:9", {"model": "gpt-oss:120b-cloud", "messages": []})


def test_refusal_survives_unwritable_audit_file(monkeypatch, offline, tmp_path):
    monkeypatch.setattr(net_policy, "AUDIT_FILE", tmp_path)      # a folder: every write fails
    assert net_policy.refuse("web search").startswith("Blocked")


def test_corrupt_mode_file_keeps_network_off(tmp_path):
    import modes

    f = tmp_path / "mode.json"
    f.write_text('{"mode": "regul', encoding="utf-8")
    mgr = modes.ModeManager(config_path=f, data_root=tmp_path)
    assert mgr.load_error and _resolve(tmp_path, mode_error=mgr.load_error).offline
    assert mgr.set_mode(modes.SetupMode.OPEN)[0] and not mgr.load_error


def test_environment_cannot_lift_regulated_lock(tmp_path, monkeypatch):
    import modes

    mgr = modes.ModeManager(config_path=tmp_path / "mode.json", data_root=tmp_path)
    mgr.set_mode(modes.SetupMode.REGULATED)
    monkeypatch.setenv("JARVIS_MODE", "open")
    assert mgr.mode == modes.SetupMode.REGULATED and mgr.chosen_regulated()


def test_offline_self_check_blocks_every_channel():
    """Runs in its own process because an audit hook cannot be removed again."""
    r = subprocess.run([sys.executable, str(ROOT / "scripts/verify_offline.py"), "--json"],
                       capture_output=True, text=True, timeout=60, cwd=ROOT, env={**os.environ, "PYTHONUTF8": "1"})
    assert r.returncode == 0, r.stdout + r.stderr
    report = json.loads(r.stdout)
    assert report["passed"] == report["total"] >= 12


@pytest.mark.parametrize("target,said,asks", [
    ("notepad", "open notepad please", False),
    ("https://youtube.com", "open youtube", False),
    ("https://www.github.com/", "go to github", False),
    ("https://example.com/a?b=1", "open https://example.com/a?b=1", False),
    ("https://youtube.com/?leak=secret", "open youtube", True),
    ("https://evil.example/x", "summarize this page", True),
    ("https://youtube.evil.com", "open youtube", True),
    ("C:/Windows/System32/calc.exe", "summarize this page", True),
    ("notepad", "", True),
])
def test_opening_something_the_user_did_not_name_asks_first(target, said, asks):
    assert bool(pc_tools.needs_approval("open_app_or_url", {"target": target}, said)) is asks
    if asks:
        assert "withheld" in pc_tools.run("open_app_or_url", {"target": target}, user_text=said)
