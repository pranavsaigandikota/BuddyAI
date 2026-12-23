from types import SimpleNamespace
import numpy as np


def test_speaker_segments_filter_other_speakers_after_enrollment():
    from audio_io import filter_speaker_segments
    segments = [SimpleNamespace(start=0.0, end=1.5, text="mine"), SimpleNamespace(start=1.5, end=3.0, text="other")]
    class Gate:
        ready = True
        def matches(self, clip):
            return bool(clip.mean() < 0.5)
    audio = np.concatenate([np.zeros(24000, dtype=np.float32), np.ones(24000, dtype=np.float32)])
    assert filter_speaker_segments(segments, audio, Gate()) == [segments[0]]


def test_installation_requires_a_specific_approval(tmp_path):
    from safety_gate import SafetyGate
    gate = SafetyGate(tmp_path / "receipts.db", tmp_path / "undo")
    action = {"command": "pip install example"}
    allowed, _, _ = gate.authorize_sync("run_powershell", action, user_text="install example")
    assert not allowed
    prompts = []
    gate.set_install_approver(lambda summary: prompts.append(summary) or True)
    allowed, _, by = gate.authorize_sync("run_powershell", action, user_text="install example")
    assert allowed and "install_prompt" in by and len(prompts) == 1
