import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"


def test_ollama_version_disables_schema_format_for_old_ollama():
    import ollama_client

    client = ollama_client.OllamaClient(host="http://127.0.0.1:19999")
    try:
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"version": "0.3.13"}

        async def _run():
            with patch.object(client._client, "get", AsyncMock(return_value=mock_resp)):
                ver = await client.version()
            assert ver == "0.3.13"
            assert client.supports_json_schema_format is False
            assert client.supports_think_flag is False

            mock_modern = MagicMock()
            mock_modern.raise_for_status = MagicMock()
            mock_modern.json.return_value = {"version": "0.9.5"}
            with patch.object(client._client, "get", AsyncMock(return_value=mock_modern)):
                ver2 = await client.version()
            assert ver2 == "0.9.5"
            assert client.supports_json_schema_format is True

        asyncio.run(_run())
    finally:
        asyncio.run(client.close())
        ollama_client._JSON_SCHEMA_SUPPORT_CACHE.pop("http://127.0.0.1:19999", None)


def test_ollama_chat_retries_with_json_string_on_format_400():
    import ollama_client

    host = "http://127.0.0.1:19998"
    ollama_client._JSON_SCHEMA_SUPPORT_CACHE.pop(host, None)
    client = ollama_client.OllamaClient(host=host)
    seen_payloads = []

    async def fake_post(url, json=None):
        seen_payloads.append(json)
        resp = MagicMock()
        if isinstance(json.get("format"), dict):
            resp.status_code = 400
            resp.text = '{"error":"json: cannot unmarshal object into Go struct field ChatRequest.format of type string"}'
            return resp
        resp.status_code = 200
        resp.json.return_value = {"message": {"content": '{"tasks": []}'}}
        return resp

    schema = {"type": "object", "properties": {"tasks": {"type": "array"}}}

    async def _run():
        with patch.object(client._client, "post", side_effect=fake_post):
            msg = await client.chat([{"role": "user", "content": "plan it"}], fmt=schema)
        assert msg["content"] == '{"tasks": []}'
        assert len(seen_payloads) == 2
        assert isinstance(seen_payloads[0]["format"], dict)
        assert seen_payloads[1]["format"] == "json"
        assert "JSON Schema" in seen_payloads[1]["messages"][0]["content"]
        assert client.supports_json_schema_format is False

    try:
        asyncio.run(_run())
    finally:
        asyncio.run(client.close())
        ollama_client._JSON_SCHEMA_SUPPORT_CACHE.pop(host, None)


def test_resolve_model_prefers_saved_then_small_never_giant():
    import ollama_client

    client = ollama_client.OllamaClient(host="http://127.0.0.1:19997")
    installed = [
        {"name": "nomic-embed-text:latest", "size": 274_000_000},
        {"name": "llama3.1:latest", "size": 4_700_000_000},
        {"name": "qwen2.5:3b", "size": 1_900_000_000},
    ]

    async def _run():
        with (
            patch.object(client, "list_models", AsyncMock(return_value=installed)),
            patch("pc_tools.chat_model", return_value="qwen2.5:0.5b"),
        ):
            chosen = await client.resolve_model()
        assert chosen == "qwen2.5:3b"

        # If only a huge model is installed, fall back to smallest non-embed so Buddy still starts.
        only_big = [
            {"name": "nomic-embed-text:latest", "size": 274_000_000},
            {"name": "llama3.1:latest", "size": 4_700_000_000},
        ]
        with (
            patch.object(client, "list_models", AsyncMock(return_value=only_big)),
            patch("pc_tools.chat_model", return_value="qwen2.5:0.5b"),
        ):
            chosen2 = await client.resolve_model()
        assert chosen2 == "llama3.1:latest"

    try:
        asyncio.run(_run())
    finally:
        asyncio.run(client.close())


def test_hardware_recommendations_and_vram_fit():
    import hw_setup

    assert hw_setup.DEFAULT_UNIVERSAL_MODEL == "qwen2.5:0.5b"

    gtx1650 = hw_setup.HardwareSpecs("NVIDIA GeForce GTX 1650", 4.0, 8.0, "i5-9300H", 8, True)
    rec = hw_setup.recommend_model(gtx1650)
    assert rec.chat_model == "qwen2.5:3b"
    assert rec.reasoning_model == "qwen3:4b"
    assert rec.num_ctx == 4096
    assert hw_setup.model_fits_vram("qwen2.5:3b", gtx1650) is True
    assert hw_setup.model_fits_vram("qwen3-vl:8b-instruct", gtx1650) is False

    weak = hw_setup.HardwareSpecs("Intel UHD", 1.0, 4.0, "Celeron", 2, False)
    rec_weak = hw_setup.recommend_model(weak)
    assert rec_weak.chat_model == "qwen2.5:0.5b"
    assert rec_weak.num_ctx == 2048

    top = hw_setup.HardwareSpecs("RTX 4070 Ti SUPER", 16.0, 32.0, "Ryzen 7", 16, True)
    rec_top = hw_setup.recommend_model(top)
    assert rec_top.chat_model == "qwen3-vl:8b-instruct"
    assert rec_top.num_ctx == 12288


def test_heuristic_router_zero_latency_and_escalates_thinking():
    import pc_tools

    assert pc_tools.classify_task("Hey, what time is it?") == "chat"
    assert pc_tools.classify_task("Open Spotify for me") == "chat"
    assert pc_tools.classify_task("Write a Python unit test to debug this traceback") == "coding"
    assert pc_tools.classify_task("Compare the tradeoffs and think carefully about system architecture") == "reasoning"


def test_screen_tracker_handles_bitblt_failure_quietly():
    import perception

    tracker = perception.ScreenTracker()
    with (
        patch.object(tracker, "foreground", return_value=perception.WindowInfo(0, "", "", "", 0)),
        patch.object(tracker, "_grab", side_effect=RuntimeError("BitBlt failed")),
    ):
        tracker._tick()
        tracker._tick()
    assert getattr(tracker, "_capture_failed", False) is True


@pytest.mark.skipif(not POWERSHELL.exists(), reason="Windows PowerShell 5.1 required")
def test_uninstaller_is_ascii_and_removes_venv(tmp_path: Path):
    script = ROOT / "scripts/uninstall_buddy.ps1"
    script.read_text(encoding="ascii")

    app_dir = tmp_path / "BuddyAI"
    (app_dir / "scripts").mkdir(parents=True)
    shutil.copy(script, app_dir / "scripts/uninstall_buddy.ps1")
    (app_dir / ".venv" / "Scripts").mkdir(parents=True)
    (app_dir / ".venv" / "Scripts" / "python.exe").write_text("stub", encoding="ascii")
    (app_dir / "logs").mkdir()
    (app_dir / "logs" / "jarvis.log").write_text("log", encoding="ascii")
    (app_dir / "__pycache__").mkdir()
    (app_dir / "data").mkdir()
    (app_dir / "data" / "settings.json").write_text("{}", encoding="ascii")

    res = subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(app_dir / "scripts/uninstall_buddy.ps1"), "-Silent", "-KeepAppDir"],
        capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert not (app_dir / ".venv").exists()
    assert not (app_dir / "logs").exists()
    assert not (app_dir / "__pycache__").exists()
    assert (app_dir / "data" / "settings.json").exists()


def test_auto_runtime_profiles_scale_across_hardware_tiers(monkeypatch):
    import auto_runtime
    import hw_setup

    cpu_only = hw_setup.HardwareSpecs("Intel UHD", 1.0, 8.0, "i3", 4, False)
    p_cpu = auto_runtime.build_runtime_profile(cpu_only)
    assert p_cpu.max_loaded_models == 1
    assert p_cpu.num_ctx == 4096   # Buddy's own instructions and tools take about 1,430 tokens
    assert p_cpu.ollama_env()["OLLAMA_KV_CACHE_TYPE"] == "q8_0"
    monkeypatch.delenv("LLAMA_ARG_CACHE_RAM", raising=False)
    assert p_cpu.ollama_env()["LLAMA_ARG_CACHE_RAM"] == "512"        # 1/16 of 8 GB
    monkeypatch.setenv("LLAMA_ARG_CACHE_RAM", "2000")
    assert p_cpu.ollama_env()["LLAMA_ARG_CACHE_RAM"] == "2000"       # the user's own value wins

    gtx1650 = hw_setup.HardwareSpecs("NVIDIA GeForce GTX 1650", 4.0, 8.0, "i5-9300H", 8, True)
    p_4gb = auto_runtime.build_runtime_profile(gtx1650)
    assert p_4gb.max_loaded_models == 2
    assert p_4gb.num_ctx == 4096
    assert p_4gb.recommended_chat == "qwen2.5:3b"
    assert p_4gb.keep_embed_during_power_task is False

    rtx4070 = hw_setup.HardwareSpecs("RTX 4070 Ti SUPER", 16.0, 32.0, "Ryzen 7", 16, True)
    p_16gb = auto_runtime.build_runtime_profile(rtx4070)
    assert p_16gb.max_loaded_models == 2
    assert p_16gb.num_ctx == 12288
    assert p_16gb.primary_keep_alive == -1


def test_auto_runtime_learns_usage_and_plans_load_offload(tmp_path: Path):
    import auto_runtime
    import hw_setup

    specs = hw_setup.HardwareSpecs("NVIDIA GeForce GTX 1650", 4.0, 8.0, "i5-9300H", 8, True)
    profile = auto_runtime.build_runtime_profile(specs)
    lg = auto_runtime.ModelUsageLedger(db_path=tmp_path / "runtime.db")

    # Record fast reliable runs on qwen2.5:3b vs OOM on llama3.1:latest
    for _ in range(3):
        lg.record_run("qwen2.5:3b", "chat", ok=True, ttft_ms=210.0, tokens_per_sec=40.0, load_ms=50.0)
    lg.record_run("llama3.1:latest", "chat", ok=False, oom=True, error="CUDA out of memory")

    assert lg.is_model_pressured("llama3.1:latest", "chat", has_gpu=True) is True
    assert lg.is_model_pressured("qwen2.5:3b", "chat", has_gpu=True) is False
    assert lg.best_learned_model(["llama3.1:latest", "qwen2.5:3b"], "chat", specs) == "qwen2.5:3b"

    # Switching to power task on 4 GB GPU unloads competing chat + embed models so nothing spills to RAM
    loaded = [
        {"name": "qwen2.5:3b", "size": 2_900_000_000, "size_vram": 2_900_000_000},
        {"name": "nomic-embed-text:latest", "size": 274_000_000, "size_vram": 274_000_000},
    ]
    unload_list = auto_runtime.plan_memory_transition("qwen3:4b", loaded, profile, is_power_task=True)
    assert "qwen2.5:3b" in unload_list
    assert "nomic-embed-text:latest" in unload_list

    # Auto-selector keeps fast chat on qwen2.5:3b and escalates coding to coder model when installed
    chosen_chat, _, is_power_chat = auto_runtime.choose_auto_model(
        "What's the weather like?",
        primary_model="qwen2.5:3b",
        reasoning_model="qwen3:4b",
        coding_model="qwen2.5-coder:3b",
        installed=["qwen2.5:3b", "qwen3:4b", "qwen2.5-coder:3b"],
        specs=specs,
        ledger_inst=lg,
    )
    assert chosen_chat == "qwen2.5:3b"
    assert is_power_chat is False

    chosen_code, label_code, is_power_code = auto_runtime.choose_auto_model(
        "Debug this Python traceback in my FastAPI backend",
        primary_model="qwen2.5:3b",
        reasoning_model="qwen3:4b",
        coding_model="qwen2.5-coder:3b",
        installed=["qwen2.5:3b", "qwen3:4b", "qwen2.5-coder:3b"],
        specs=specs,
        ledger_inst=lg,
    )
    assert chosen_code == "qwen2.5-coder:3b"
    assert label_code == "coding"
    assert is_power_code is True


def test_auto_runtime_verify_and_evictor(tmp_path: Path):
    import auto_runtime
    import hw_setup

    specs = hw_setup.HardwareSpecs("NVIDIA GeForce GTX 1650", 4.0, 8.0, "i5-9300H", 8, True)
    prof = auto_runtime.build_runtime_profile(specs)
    ev = auto_runtime.IdleEvictor(host="http://127.0.0.1:19996")
    ev.touch("qwen3:4b")
    with (
        patch.object(auto_runtime, "loaded_models_sync", return_value=[{"name": "qwen3:4b", "size": 2_600_000_000}]),
        patch.object(auto_runtime, "_unload_model_sync", return_value=True) as mock_unload,
    ):
        evicted = ev.run_once(primary_model="qwen2.5:3b", profile=prof, now=ev._last_use["qwen3:4b"] + 300.0)
    assert evicted == ["qwen3:4b"]
    mock_unload.assert_called_once()

