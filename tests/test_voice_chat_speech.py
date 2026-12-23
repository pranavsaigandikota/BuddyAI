from unittest.mock import patch


def test_speech_requires_active_voice_chat():
    import audio_io
    with (patch.object(audio_io.settings, 'tts_enabled', True),
          patch.object(audio_io.settings, 'mic_enabled', True),
          patch.object(audio_io.settings, 'wake_word_required', True)):
        speaker = audio_io.Speaker()
        turn = speaker.begin_turn()
        speaker.say('A typed response', turn)
        assert speaker._text_q.empty()
        with patch.object(audio_io.settings, 'wake_word_required', False):
            speaker.say('A voice response', turn)
            assert not speaker._text_q.empty()
