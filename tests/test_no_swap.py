import auto_runtime
import hw_setup
import pc_tools
import resource_monitor


def _pick(tmp_path, deep=False):
    specs = hw_setup.HardwareSpecs("NVIDIA GeForce GTX 1650", 4.0, 8.0, "i5", 8, True)
    return auto_runtime.choose_auto_model(
        "Debug this Python traceback in my FastAPI backend",
        primary_model="qwen2.5:3b", reasoning_model="qwen3:4b", coding_model="qwen2.5-coder:3b",
        installed=["qwen2.5:3b", "qwen3:4b", "qwen2.5-coder:3b"], specs=specs, deep=deep,
        ledger_inst=auto_runtime.ModelUsageLedger(tmp_path / "usage.db"),
    )[0]


def test_no_swap_keeps_the_resident_model(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_NO_SWAP", "1")
    assert _pick(tmp_path) == "qwen2.5:3b"
    assert _pick(tmp_path, deep=True) != "qwen2.5:3b"
    monkeypatch.delenv("JARVIS_NO_SWAP")
    assert _pick(tmp_path) == "qwen2.5-coder:3b"


def test_typed_chat_uses_the_same_context_as_voice(monkeypatch):
    monkeypatch.setattr(pc_tools, "effective_ctx", lambda: 8192)
    assert resource_monitor.monitor.effective_model("m")[1] == 8192
