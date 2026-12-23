from unittest.mock import patch
import pytest


def test_study_uses_installed_model_when_configured_model_missing():
    import study
    models = {"models": [{"name": "nomic-embed-text:latest", "size": 10}, {"name": "qwen2.5vl:3b", "size": 100}]}
    with (patch('study.pc_tools.chat_model', return_value='qwen2.5:0.5b'),
          patch('study.pc_tools._ollama', return_value=models),
          patch('resource_monitor.monitor.effective_model', return_value=('qwen2.5:0.5b', 4096, 'busy'))):
        assert study._study_model() == 'qwen2.5vl:3b'


def test_study_asks_to_install_when_no_chat_model_exists():
    import study
    with patch('study.pc_tools._ollama', return_value={'models': []}):
        with pytest.raises(RuntimeError, match='No chat model is installed'):
            study._study_model()
