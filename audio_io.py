"""Low-latency voice I/O.

Input:  mic (16 kHz, 32 ms frames) -> wake detect (phrase/STT on AUDIO.wake_word, or
        openWakeWord when wake_model is a model id/path) + Silero VAD (CPU/ONNX)
        -> endpointing -> faster-whisper distil-large-v3 (CUDA int8_float16).
Output: sentence queue -> F5-TTS zero-shot clone (reference cached on GPU once)
        -> callback-driven playback that can be cut instantly (barge-in / Stop button).

Barge-in without an echo canceller: while Buddy talks we learn how loud its own
voice is in the mic (echo coupling) and only treat speech as an interruption when the
mic is clearly louder than that echo *and* VAD is confident for ~260 ms. Saying the
wake word always interrupts (phrase mode: short VAD clip + STT while speaking).
"""
from __future__ import annotations

import difflib
import logging
import queue
import re
import threading
import time
from collections import deque
from typing import Callable

import numpy as np
import sounddevice as sd

import microphones
from config import AUDIO, DATA_DIR, VOICE
from core import Status, bus, settings, state, wake_phrase

log = logging.getLogger("jarvis.audio")

def voice_chat_speech_enabled() -> bool:
    """Spoken replies are reserved for an active voice conversation."""
    return bool(settings.tts_enabled and settings.mic_enabled and not settings.wake_word_required)

def wake_pattern(phrase: str):
    pattern = r"[\s,]+".join(re.escape(word) for word in phrase.split())
    greeting = r"(?:(?:hey|hi|ok|okay|yo)[\s,]+)?" if len(phrase.split()) == 1 else ""
    return re.compile(rf"^\s*{greeting}{pattern}\b[\s,.!?:;-]*", re.I)


WAKE_PREFIX = wake_pattern(AUDIO.wake_word)
PHRASE_WAKE = (AUDIO.wake_model or "phrase").strip().lower() in {"", "phrase", "stt"}
HALLUCINATIONS = {
    "", "you", "thank you", "thanks for watching", "bye", "okay", "ok", "oh", "ah", "um", "uh",
    "thank you for watching", "subtitles by the amara.org community", "thanks for watching.",
    "i'm sorry", "i'm sorry.", "hmm", "mm", "mhm",
}
_VOICE_SWITCH = object()
_WARM_UP = object()
_VOICE_UNLOAD = object()
_ENROLL_VOICE = re.compile(
    r"\b(this is my voice|learn my voice|enroll my voice|remember my voice|lock onto my voice)\b",
    re.I,
)


def voice_barge_enabled(wake_required: bool, configured: bool) -> bool:
    return configured or not wake_required


def filter_speaker_segments(segments, audio: np.ndarray, gate):
    """Filter separable long segments after enrollment; overlapping voices may remain."""
    if not gate.ready or len(segments) < 2:
        return segments
    kept = []
    for segment in segments:
        start = max(0, int(segment.start * AUDIO.sample_rate))
        end = min(audio.size, int(segment.end * AUDIO.sample_rate))
        # Tiny segments do not contain enough speaker information to compare reliably.
        if end - start < int(1.0 * AUDIO.sample_rate) or gate.matches(audio[start:end]):
            kept.append(segment)
    return kept


# ============================================================================ text-to-speech
def clean_for_speech(text: str) -> str:
    text = re.sub(r"```.*?```", " I've put the code in the panel. ", text, flags=re.S)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"https?://\S+", "a link", text)
    text = re.sub(r"[*_#>|~]+", "", text)
    text = re.sub(r"^\s*[-•]\s+", "", text, flags=re.M)
    text = text.replace("&", " and ").replace("->", " to ").replace("=>", " to ")
    return re.sub(r"\s+", " ", text).strip()


def bounded_speech(text: str, max_bytes: int):
    """Keep F5 inputs bounded even when punctuation is missing for a long stretch."""
    part = ""
    for word in text.split():
        if part and len(f"{part} {word}".encode()) > max_bytes:
            yield part
            part = ""
        while len(word.encode()) > max_bytes:
            cut = len(word.encode()[:max_bytes].decode(errors="ignore"))
            yield word[:cut]
            word = word[cut:]
        if word:
            part = f"{part} {word}" if part else word
    if part:
        yield part


class F5Voice:
    """F5-TTS with the speaker reference preprocessed and pinned on the GPU."""

    rate = 24000

    def __init__(self) -> None:
        import torch
        import torchaudio
        from f5_tts.api import F5TTS
        from f5_tts.infer.utils_infer import chunk_text, hop_length, preprocess_ref_audio_text, target_rms, target_sample_rate
        from f5_tts.model.utils import convert_char_to_pinyin

        self.torch = torch
        self._pinyin = convert_char_to_pinyin
        self._chunk = chunk_text
        self.hop = hop_length
        self._torchaudio = torchaudio
        self._preprocess = preprocess_ref_audio_text
        self.target_rms, self.target_sr = target_rms, target_sample_rate
        t0 = time.perf_counter()
        api = F5TTS(model=VOICE.f5_model, device="cuda")
        self.model, self.vocoder = api.ema_model, api.vocoder
        self.voice = ""
        self.load_ref(settings.voice)
        self.synth("Systems online.")  # compile kernels / warm cuDNN
        log.info("F5-TTS ready (%s) in %.1fs", self.voice, time.perf_counter() - t0)

    def load_ref(self, name: str) -> None:
        wav = VOICE.ref_wav(name)
        txt = wav.with_suffix(".txt")
        ref_txt = txt.read_text(encoding="utf-8").strip() if txt.exists() else ""
        if not ref_txt:
            raise RuntimeError(f"Missing transcript {txt} (F5 needs the exact words spoken in the reference)")
        ref_file, ref_text = self._preprocess(str(wav), ref_txt, show_info=lambda *_: None)
        audio, sr = self._torchaudio.load(ref_file)
        if audio.shape[0] > 1:
            audio = audio.mean(0, keepdim=True)
        ref_rms = float(self.torch.sqrt(self.torch.mean(audio**2)))
        if ref_rms < self.target_rms:
            audio = audio * self.target_rms / ref_rms
        if sr != self.target_sr:
            audio = self._torchaudio.transforms.Resample(sr, self.target_sr)(audio)
        cond = audio.to("cuda")
        ref_dur = cond.shape[-1] / self.target_sr
        # synth() reads these together; the Speaker only calls load_ref from the synth thread.
        self.ref_text, self.ref_rms, self.cond = ref_text, ref_rms, cond
        self.ref_len = cond.shape[-1] // self.hop
        self.max_chars = max(60, int(len(ref_text.encode()) / ref_dur * (22 - ref_dur) * VOICE.speed))
        self.voice = name
        log.info("voice reference: %s (%.1fs)", wav.name, ref_dur)

    def synth(self, text: str) -> np.ndarray:
        out = []
        for piece in self._chunk(text, max_chars=self.max_chars):
            for part in bounded_speech(piece, self.max_chars):
                out.append(self._synth_piece(part))
        return np.concatenate(out) if out else np.zeros(0, np.float32)

    def _synth_piece(self, piece: str) -> np.ndarray:
        torch = self.torch
        gen_len = len(piece.encode())
        ref_tlen = len(self.ref_text.encode())
        duration = self.ref_len + int(self.ref_len / ref_tlen * gen_len / VOICE.speed * 1.12)
        with torch.inference_mode():
            mel, _ = self.model.sample(
                cond=self.cond,
                text=self._pinyin([self.ref_text + piece]),
                duration=duration,
                steps=VOICE.nfe_step,
                cfg_strength=VOICE.cfg_strength,
                sway_sampling_coef=-1,
            )
            mel = mel.to(torch.float32)[:, self.ref_len :, :].permute(0, 2, 1)
            wav = self.vocoder.decode(mel)
            if self.ref_rms < self.target_rms:
                wav = wav * self.ref_rms / self.target_rms
        return wav.squeeze().float().cpu().numpy()


class PiperVoice:
    """Light neural voice that runs on the CPU; the voice file downloads once into data/piper."""

    rate = 24000

    def __init__(self) -> None:
        from piper_tts import PiperVoice as _Piper
        from piper_tts.download_voices import download_voice

        from config import DATA_DIR

        folder = DATA_DIR / "piper"
        folder.mkdir(parents=True, exist_ok=True)
        if not (folder / f"{VOICE.piper_voice}.onnx").exists():
            bus.emit("boot", "Downloading voice (60 MB, once)...")
        name = download_voice(VOICE.piper_voice, folder)
        self.voice = _Piper.load(str(folder / f"{name}.onnx"))

    def synth(self, text: str) -> np.ndarray:
        chunks = list(self.voice.synthesize(text))
        if not chunks:
            return np.zeros(0, np.float32)
        audio = np.concatenate([c.audio_float_array for c in chunks]).astype(np.float32)
        src = chunks[0].sample_rate
        if src == self.rate:
            return audio
        n = int(len(audio) * self.rate / src)
        return np.interp(np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio).astype(np.float32)


class SapiVoice:
    """Windows built-in voice. Fallback when F5 can't load; rendered to memory so playback is shared."""

    rate = 24000

    def __init__(self) -> None:
        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        self.voice = win32com.client.Dispatch("SAPI.SpVoice")
        for tok in self.voice.GetVoices():
            if "David" in tok.GetDescription() or "George" in tok.GetDescription():
                self.voice.Voice = tok
                break
        self._wc = win32com.client

    def synth(self, text: str) -> np.ndarray:
        stream = self._wc.Dispatch("SAPI.SpMemoryStream")
        stream.Format.Type = 22  # SAFT24kHz16BitMono
        self.voice.AudioOutputStream = stream
        self.voice.Speak(text)
        data = np.frombuffer(bytes(stream.GetData()), dtype=np.int16).astype(np.float32) / 32768.0
        return data


def _cloned_voice_installed() -> bool:
    """F5-TTS is an optional extra, and it only runs with a CUDA build of PyTorch."""
    import importlib.util

    if importlib.util.find_spec("f5_tts") is None:
        return False
    import torch

    return torch.cuda.is_available()


class Speaker:
    """Sentence queue -> synth thread -> callback playback. ``stop()`` is instant."""

    def __init__(self) -> None:
        self.engine = None
        self.engine_name = "none"
        self._text_q: queue.Queue = queue.Queue()
        self._chunks: deque[np.ndarray] = deque()
        self._chunk_pos = 0
        self._lock = threading.Lock()
        self.turn = 0
        self._cancelled_through = 0
        self._open_turns: set[int] = set()
        self._pending = 0
        self.playing = False
        self.playback_rms = 0.0
        self._stream: sd.OutputStream | None = None
        self.ready = threading.Event()
        self._fx = np.zeros(0, np.float32)       # chimes: mixed in, never count as "speaking"
        self.recent_spoken: deque[tuple[float, str]] = deque(maxlen=12)
        self.last_audio_end = 0.0

    # ---------------------------------------------------------------- setup
    def load(self) -> None:
        """The voice model only occupies GPU memory while spoken replies are on; it loads on the synth thread."""
        self._stream = sd.OutputStream(
            samplerate=24000, channels=1, dtype="float32", blocksize=480, callback=self._callback,
            device=AUDIO.output_device,
        )
        self._stream.start()
        threading.Thread(target=self._synth_loop, name="tts", daemon=True).start()
        bus.on("setting:voice", lambda name: self._text_q.put((_VOICE_SWITCH, name)))
        def update_speech(_value) -> None:
            if voice_chat_speech_enabled():
                self._text_q.put((_WARM_UP, None))
            else:
                self.stop()
                self._text_q.put((_VOICE_UNLOAD, None))
        for key in ("tts_enabled", "mic_enabled", "wake_word_required"):
            bus.on(f"setting:{key}", update_speech)
        if voice_chat_speech_enabled():
            self._text_q.put((_WARM_UP, None))
        self.ready.set()

    def _ensure_engine(self) -> None:
        if self.engine is not None:
            return
        import hw_setup

        if VOICE.engine == "f5" and hw_setup.gpu_voice_ok() and _cloned_voice_installed():
            try:
                bus.emit("boot", "Loading cloned voice (F5-TTS)...")
                self.engine, self.engine_name = F5Voice(), "f5"
            except Exception as e:
                log.exception("F5-TTS failed, falling back to the CPU voice: %s", e)
        if self.engine is None and VOICE.engine != "sapi":
            try:
                self.engine, self.engine_name = PiperVoice(), "piper"
            except Exception as e:
                log.exception("Piper voice failed, falling back to Windows SAPI: %s", e)
                bus.emit("toast", f"Voice failed to load ({e}); using the Windows voice.")
        if self.engine is None:
            self.engine, self.engine_name = SapiVoice(), "sapi"
        log.info("voice engine: %s", self.engine_name)

    # ---------------------------------------------------------------- API
    def begin_turn(self) -> int:
        with self._lock:
            self.turn += 1
            self._open_turns.add(self.turn)
            return self.turn

    def say(self, text: str, turn: int) -> None:
        text = clean_for_speech(text)
        if not text or not voice_chat_speech_enabled():
            return
        with self._lock:
            if turn <= self._cancelled_through:
                return
            self._pending += 1
            self.recent_spoken.append((time.time(), text))
        self._text_q.put((turn, text))

    def end_turn(self, turn: int) -> None:
        with self._lock:
            self._open_turns.discard(turn)
        self._maybe_done()

    def stop(self) -> None:
        """Cut speech now and drop everything queued."""
        with self._lock:
            self._cancelled_through = self.turn
            self._open_turns.clear()
            self._chunks.clear()
            self._chunk_pos = 0
            self._pending = 0
            while not self._text_q.empty():
                try:
                    self._text_q.get_nowait()
                except queue.Empty:
                    break
        if self.playing:
            self.playing = False
            bus.emit("speech_stopped", None)

    @property
    def busy(self) -> bool:
        return self.playing or self._pending > 0 or bool(self._open_turns) or bool(self._chunks)

    def play_fx(self, wave: np.ndarray) -> None:
        """Mix a UI sound into the output; overlapping sounds are summed."""
        with self._lock:
            if self._fx.size < wave.size:
                self._fx = np.pad(self._fx, (0, wave.size - self._fx.size))
            self._fx = self._fx.copy()
            self._fx[: wave.size] += wave

    # ---------------------------------------------------------------- internals
    def _synth_loop(self) -> None:
        while True:
            turn, text = self._text_q.get()
            if turn is _WARM_UP:
                if voice_chat_speech_enabled():
                    self._ensure_engine()
                continue
            if turn is _VOICE_UNLOAD:
                if not voice_chat_speech_enabled():
                    self.engine = None
                    self.engine_name = ""
                    import gc
                    import sys
                    gc.collect()
                    torch = sys.modules.get("torch")
                    if torch is not None and torch.cuda.is_available():
                        torch.cuda.empty_cache()
                continue
            if turn is _VOICE_SWITCH:
                if hasattr(self.engine, "load_ref"):
                    try:
                        self.engine.load_ref(text)
                        bus.emit("toast", f"Voice: {text}")
                    except Exception as e:
                        log.exception("voice switch failed")
                        bus.emit("toast", f"Couldn't load voice '{text}': {e}")
                continue
            if turn <= self._cancelled_through:
                continue
            t0 = time.perf_counter()
            try:
                self._ensure_engine()
                if isinstance(self.engine, F5Voice) and self.engine.voice != settings.voice:
                    try:
                        self.engine.load_ref(settings.voice)
                    except Exception as exc:
                        log.warning("Could not switch voice: %s", exc)
                        bus.emit("toast", "Could not load the selected voice. Using the previous voice.")
                        settings.set("voice", self.engine.voice)
                wav = self.engine.synth(text)
            except Exception:
                log.exception("TTS synth failed for %r", text[:60])
                wav = np.zeros(0, np.float32)
            log.debug("tts %.0f ms for %d chars", (time.perf_counter() - t0) * 1000, len(text))
            with self._lock:
                if turn <= self._cancelled_through:
                    continue
                self._pending = max(0, self._pending - 1)
                if wav.size:
                    self._chunks.append(np.clip(wav, -1, 1).astype(np.float32))
                    self._chunks.append(np.zeros(int(24000 * 0.12), np.float32))
            self._maybe_done()

    def _callback(self, outdata, frames, _time, _status) -> None:
        out = outdata[:, 0]
        out.fill(0)
        filled = 0
        with self._lock:
            while filled < frames and self._chunks:
                chunk = self._chunks[0]
                take = min(frames - filled, chunk.size - self._chunk_pos)
                out[filled : filled + take] = chunk[self._chunk_pos : self._chunk_pos + take]
                filled += take
                self._chunk_pos += take
                if self._chunk_pos >= chunk.size:
                    self._chunks.popleft()
                    self._chunk_pos = 0
            has_more = bool(self._chunks)
            if self._fx.size:
                n = min(frames, self._fx.size)
                out[:n] += self._fx[:n]
                self._fx = self._fx[n:]
        self.playback_rms = float(np.sqrt(np.mean(out**2))) if filled else 0.0
        if filled and not self.playing:
            self.playing = True
            bus.emit("speech_started", None)
        elif not filled and not has_more and self.playing:
            self.playing = False
            self.last_audio_end = time.time()
            threading.Thread(target=self._maybe_done, daemon=True).start()

    def _maybe_done(self) -> None:
        if not self.busy:
            bus.emit("speech_done", None)


# ============================================================================ speech input
class Listener(threading.Thread):
    """Mic -> wake word / VAD state machine -> STT -> ``on_utterance(text)``."""

    def __init__(self, speaker: Speaker, on_utterance: Callable[[str], None]) -> None:
        super().__init__(name="listener", daemon=True)
        self.speaker = speaker
        self.on_utterance = on_utterance
        self._frames: queue.Queue[np.ndarray] = queue.Queue(maxsize=400)
        self._stream: sd.InputStream | None = None
        self.ready = threading.Event()
        self.mode = "idle"            # idle | armed | recording
        self.armed_by = "wake"
        self.armed_until = 0.0
        self.follow_up_until = 0.0
        self._rec_needs_wake = False  # phrase mode: this clip must start with wake_word
        self.echo_coupling = 1.5            # conservative until learned from real playback
        self._echo_ratios: deque[float] = deque(maxlen=400)
        self.pb_env = 0.0
        self.level = 0.0
        self._noise_rms = AUDIO.speech_rms_min / 3
        self._reject_until = 0.0            # cooldown after ignored ambient / no-wake clips
        self._stt_q: queue.Queue = queue.Queue()
        self.mic_name = ""                  # what is open right now
        self._stream_lock = threading.RLock()
        self._mic_search = False
        self._next_search = 0.0
        self._silent_since = 0.0
        self._has_heard: set[str] = set()       # microphones that delivered sound since Buddy started
        bus.on("setting:mic_enabled", self._on_mic_toggle)
        bus.on("setting:microphone", lambda _name: self.use_microphone())
        bus.on("speech_done", lambda _: self._open_follow_up())

    # ---------------------------------------------------------------- setup
    def load(self) -> None:
        import torch  # noqa: F401  (loads cuDNN/cuBLAS DLLs that CTranslate2 needs)
        from faster_whisper import WhisperModel
        from silero_vad import load_silero_vad

        bus.emit("boot", "Loading ears (wake word, VAD, Whisper)...")
        t0 = time.perf_counter()
        self.vad = load_silero_vad(onnx=True)
        self.torch = torch
        self.wake = None
        if not PHRASE_WAKE:
            from openwakeword.model import Model as WakeModel
            self.wake = WakeModel(wakeword_models=[AUDIO.wake_model], inference_framework="onnx")
            log.info("openWakeWord model: %s", AUDIO.wake_model)
        else:
            log.info("phrase wake word: %r (STT match; no openWakeWord model)", AUDIO.wake_word)
        self.stt = None
        self._whisper = WhisperModel
        log.info("speech input ready in %.1fs", time.perf_counter() - t0)
        threading.Thread(target=self._stt_loop, name="stt", daemon=True).start()
        if settings.mic_enabled:
            self._stt_q.put(_WARM_UP)
        self.ready.set()

    def _ensure_stt(self) -> None:
        """Whisper only occupies GPU memory once the microphone has been on; it loads on the stt thread."""
        if self.stt is not None:
            return
        import hw_setup

        t0 = time.perf_counter()
        if AUDIO.stt_device == "cuda" and hw_setup.gpu_voice_ok():
            try:
                self.stt = self._whisper(AUDIO.stt_model, device="cuda", compute_type=AUDIO.stt_compute_type)
                log.info("Speech recognition model: %s (GPU)", AUDIO.stt_model)
            except Exception as e:
                log.warning("Whisper on GPU failed (%s); using the CPU model", e)
        if self.stt is None:
            self.stt = self._whisper(AUDIO.stt_cpu_model, device="cpu", compute_type="int8")
            log.info("Speech recognition model: %s (CPU)", AUDIO.stt_cpu_model)
        list(self.stt.transcribe(np.zeros(16000, np.float32), language=AUDIO.stt_language, beam_size=1)[0])
        log.info("Whisper ready in %.1fs", time.perf_counter() - t0)

    def _on_mic_toggle(self, enabled: bool) -> None:
        if enabled:
            self._stt_q.put(_WARM_UP)
            self._open_stream()
        else:
            self._close_stream()
            self.mode = "idle"
            if state.status in (Status.LISTENING, Status.IDLE):
                state.set_status(Status.IDLE, "mic muted")

    def _open_stream(self, mic: dict | None = None) -> None:
        with self._stream_lock:
            if self._stream is not None:
                return
            tries = []
            try:
                if AUDIO.input_device is None:
                    mic = mic or microphones.pick(settings.microphone)
                    tries = [mic] if mic else []
            except Exception as e:
                log.warning("could not list microphones: %s", e)
            # The last try is whatever Windows gives a program that does not ask for a particular one.
            for m in [*tries, {"index": AUDIO.input_device, "name": "Windows default"}]:
                try:
                    self._stream = microphones.open_stream(m["index"], AUDIO.sample_rate, AUDIO.frame_samples, self._callback)
                    self.mic_name, self._silent_since = m["name"], time.monotonic()
                    log.info("microphone open: %s", m["name"])
                    if settings.microphone and m["name"] != settings.microphone:
                        bus.emit("toast", f"{settings.microphone} isn't available, so I'm using {m['name']}.")
                    return
                except Exception as e:
                    log.error("microphone failed (%s): %s", m["name"], e)
                    error = e
            bus.emit("toast", f"Microphone unavailable: {error}")

    def _close_stream(self) -> None:
        with self._stream_lock:
            s, self._stream = self._stream, None
            if s is not None:
                try:
                    s.stop()
                    s.close()
                except Exception as e:              # it may have been unplugged
                    log.info("microphone did not close cleanly: %s", e)
                log.info("microphone closed")

    def use_microphone(self, mic: dict | None = None) -> None:
        """Switch at once, to ``mic`` or to the one in the settings."""
        if settings.mic_enabled:
            with self._stream_lock:
                self._close_stream()
                self._open_stream(mic)

    def find_microphone(self) -> str:
        """Try every microphone while the user talks and keep the one that hears best. Returns its name, or ""."""
        with self._stream_lock:
            self._close_stream()
            try:
                best = microphones.loudest(3.0)
            finally:
                if settings.mic_enabled:
                    self._open_stream()
        if best:
            settings.set("microphone", best["name"])
        return best["name"] if best else ""

    def _watch_microphone(self, clock: float, rms: float | None) -> None:
        """In Automatic, leave a microphone that delivers nothing at all."""
        if rms is not None and rms > microphones.DEAD_RMS:
            self._silent_since = clock
            self._has_heard.add(self.mic_name)
        if self.mic_name in self._has_heard:
            return              # it works. Microphones with noise removal send pure silence in a quiet room
        if settings.microphone or AUDIO.input_device is not None or not settings.mic_enabled or self._mic_search:
            return
        if clock - self._silent_since < 8 or clock < self._next_search:
            return
        self._mic_search, self._next_search = True, clock + 120

        def search() -> None:
            try:
                old = self.mic_name
                best = microphones.loudest(skip=old)
                if best:
                    self.use_microphone(best)
                    bus.emit("toast", f"{old or 'Your microphone'} is silent, so I switched to {best['name']}.")
                else:
                    bus.emit("toast", "I can't hear any microphone. Check that one is plugged in and not muted.")
            except Exception:
                log.exception("looking for a working microphone failed")
            finally:
                self._silent_since = time.monotonic()
                self._mic_search = False

        threading.Thread(target=search, name="mic-search", daemon=True).start()

    def _callback(self, indata, frames, _t, _status) -> None:
        try:
            self._frames.put_nowait(indata[:, 0].copy())
        except queue.Full:
            pass

    def why(self) -> str:
        """One plain sentence about what the microphone is doing right now."""
        if not settings.mic_enabled:
            return "The microphone is turned off."
        if self._stream is None:
            return "No microphone could be opened. Check that one is plugged in and that Windows lets apps use it."
        name = self.mic_name or "The microphone"
        if time.monotonic() - self._silent_since > 5:
            if self.mic_name in self._has_heard:
                return f"{name} works, but hears nothing right now. If you are talking, it may be muted."
            return f"{name} is connected but completely silent. It may be muted or switched off."
        if self.speaker.playing:
            return "I'm talking, so I'm not listening for commands yet."
        if self._stt_q.unfinished_tasks:
            return "I heard you and I'm working out the words."
        if self.mode == "recording":
            return "I can hear you."
        if settings.wake_word_required and self.mode != "armed":
            return f"{name} works. I'm waiting for \u201c{wake_phrase()}\u201d."
        return f"{name} works. I'm listening, just talk."

    # ---------------------------------------------------------------- state machine
    def arm(self, seconds: float | None = None, by: str = "wake") -> None:
        """Listen for a command without the wake word (wake / push-to-talk / follow-up)."""
        if not settings.mic_enabled or self._stream is None:
            state.set_status(Status.IDLE, "Microphone unavailable")
            return
        self.armed_by = by
        self.armed_until = time.monotonic() + (seconds or AUDIO.no_speech_timeout_s)
        self.mode = "armed"
        state.set_status(Status.LISTENING)

    def _open_follow_up(self) -> None:
        if AUDIO.follow_up_window_s > 0 and settings.mic_enabled and self.mode != "recording":
            self.follow_up_until = time.time() + AUDIO.follow_up_window_s
            self.arm(AUDIO.follow_up_window_s, by="follow_up")
            if self.speaker.last_audio_end and time.time() - self.speaker.last_audio_end < 2:
                bus.emit("follow_up_open", None)

    def run(self) -> None:
        self.ready.wait()
        if settings.mic_enabled:
            self._open_stream()
        pad_frames = max(1, AUDIO.speech_pad_ms * AUDIO.sample_rate // 1000 // AUDIO.frame_samples)
        preroll: deque[np.ndarray] = deque(maxlen=pad_frames)
        wake_buf = np.zeros(0, np.int16)
        rec: list[np.ndarray] = []
        silence_ms = speech_ms = start_ms = 0.0
        barge_ms = 0.0
        frame_ms = AUDIO.frame_samples * 1000 / AUDIO.sample_rate

        last_frame_at = time.monotonic()
        while True:
            try:
                frame = self._frames.get(timeout=0.2)
            except queue.Empty:
                frame = None
            clock = time.monotonic()
            if self.mode == "armed" and clock >= self.armed_until:
                self.mode = "idle"
                start_ms = 0.0
                preroll.clear()
                if state.status == Status.LISTENING:
                    state.set_status(Status.IDLE)
                    if self.armed_by != "follow_up":
                        bus.emit("listen_timeout", None)
            if frame is None:
                self._watch_microphone(clock, None)
                if self.mode == "recording" and clock - last_frame_at >= 1.0:
                    self.mode = "idle"
                    rec.clear()
                    preroll.clear()
                    self.vad.reset_states()
                    if state.status == Status.LISTENING:
                        state.set_status(Status.IDLE, "Microphone signal interrupted")
                continue
            last_frame_at = clock
            if not settings.mic_enabled:
                preroll.clear()
                continue
            now = time.time()
            rms = float(np.sqrt(np.mean(frame**2)))
            self.level = 0.8 * self.level + 0.2 * rms
            self._watch_microphone(clock, rms)
            prob = float(self.vad(self.torch.from_numpy(frame), AUDIO.sample_rate).item())
            # Half-duplex: while Buddy is generating/speaking (and briefly after) the mic is not
            # treated as user speech, so its own voice can never become a command.
            talking = self.speaker.busy
            deaf = talking or (now - self.speaker.last_audio_end) < AUDIO.post_speech_deaf_s

            # --- openWakeWord path (skipped in phrase/STT wake mode)
            phrase_wake = PHRASE_WAKE or bool(getattr(settings, "wake_phrase", ""))
            if self.wake is not None and not phrase_wake:
                wake_buf = np.concatenate([wake_buf, (frame * 32767).astype(np.int16)])
                woke = False
                threshold = AUDIO.wake_threshold_while_speaking if talking else AUDIO.wake_threshold
                while wake_buf.size >= 1280:
                    chunk, wake_buf = wake_buf[:1280], wake_buf[1280:]
                    score = self.wake.predict(chunk).get(AUDIO.wake_model, 0.0)
                    if score >= threshold:
                        woke = True
                if woke and self.mode != "recording":
                    self.wake.reset()
                    if talking:
                        self.speaker.stop()
                        bus.emit("barge_in", "wake")
                    bus.emit("wake", None)
                    self.arm()
                    preroll.clear()
                    continue

            if deaf and self.mode != "recording" and not self.speaker.playing:
                preroll.clear()
                barge_ms = 0.0
                continue

            if self.mode != "recording" and self._stt_q.unfinished_tasks:
                preroll.clear()
                continue

            # --- while speaking: voice barge-in (optional) or phrase-wake hunt
            if self.speaker.playing and self.mode != "recording":
                hunt_wake = phrase_wake and settings.wake_word_required
                # In an active voice conversation, allow natural interruptions.
                # Wake-word mode retains its stricter wake confirmation.
                voice_barge = voice_barge_enabled(settings.wake_word_required, AUDIO.barge_in_by_voice)
                if not voice_barge and not hunt_wake:
                    preroll.clear()
                    continue
                self.pb_env = max(self.speaker.playback_rms, self.pb_env * 0.85)
                if self.pb_env > 0.003:
                    self._echo_ratios.append(rms / self.pb_env)
                if len(self._echo_ratios) >= 20:
                    self.echo_coupling = float(np.percentile(self._echo_ratios, 80))
                loud = rms > max(0.02, AUDIO.barge_in_echo_ratio * self.echo_coupling * self.pb_env)
                speechish = prob >= AUDIO.barge_in_vad and (loud or hunt_wake)
                barge_ms = barge_ms + frame_ms if speechish else 0.0
                preroll.append(frame)
                if barge_ms >= AUDIO.barge_in_ms:
                    if voice_barge and not hunt_wake:
                        log.info("barge-in (voice)")
                        self.speaker.stop()
                        bus.emit("barge_in", "voice")
                        needs_wake = False
                    else:
                        # Confirm wake word via STT before treating as interrupt.
                        needs_wake = True
                    rec, speech_ms, silence_ms, barge_ms = list(preroll), barge_ms, 0.0, 0.0
                    for _ in range(min(len(self._echo_ratios), 12)):
                        self._echo_ratios.pop()  # the user's own voice isn't echo
                    self.mode = "recording"
                    self._rec_needs_wake = needs_wake
                    if not needs_wake:
                        state.set_status(Status.LISTENING)
                continue
            barge_ms = 0.0

            # Phrase wake: VAD-record while idle, then require wake_word in the transcript.
            listening_open = (
                (not settings.wake_word_required)
                or self.mode == "armed"
                or (phrase_wake and self.mode == "idle")
            )
            # Learn the room floor only from non-speech, never from the user's voice.
            if prob < 0.2 and not talking:
                self._noise_rms = 0.98 * self._noise_rms + 0.02 * rms
            energy_floor = max(AUDIO.speech_rms_min, self._noise_rms * 2.5)
            loud_enough = rms >= energy_floor
            # Don't open a new clip while we're already handling one (or thinking/acting).
            busy_turn = state.status in (
                Status.TRANSCRIBING, Status.THINKING, Status.SPEAKING,
            )
            if self.mode != "recording":
                preroll.append(frame)
                if now < self._reject_until or busy_turn or self._stt_q.unfinished_tasks:
                    start_ms = 0.0
                    continue
                # After an explicit wake or push-to-talk, let softer speech start the command.
                start_thr = (
                    AUDIO.vad_threshold - 0.12 if self.mode == "armed" else AUDIO.idle_vad_threshold
                )
                start_ms = start_ms + frame_ms if listening_open and loud_enough and prob >= start_thr else 0.0
                if start_ms >= AUDIO.speech_start_ms:
                    self._rec_needs_wake = (
                        phrase_wake and settings.wake_word_required and self.mode == "idle"
                    )
                    self.mode = "recording"
                    rec, speech_ms, silence_ms = list(preroll), start_ms, 0.0
                    start_ms = 0.0
                    if not self._rec_needs_wake:
                        state.set_status(Status.LISTENING)
                continue

            # --- recording: count speech only when VAD + energy agree (filters room chatter)
            rec.append(frame)
            cont_thr = AUDIO.vad_threshold - 0.1
            if loud_enough and prob >= cont_thr:
                speech_ms += frame_ms
                silence_ms = 0.0
            else:
                silence_ms += frame_ms
            total_s = len(rec) * frame_ms / 1000
            needs_wake = getattr(self, "_rec_needs_wake", False)
            max_s = AUDIO.max_wake_utterance_s if needs_wake else AUDIO.max_utterance_s
            # Once you've said something, a short pause ends the turn → reply (don't hang on noise).
            end_sil = AUDIO.end_silence_ms
            if silence_ms >= end_sil or total_s >= max_s:
                self._rec_needs_wake = False
                self.mode = "idle"
                self.vad.reset_states()
                preroll.clear()
                if speech_ms >= AUDIO.min_speech_ms:
                    if not needs_wake:
                        state.set_status(Status.TRANSCRIBING)
                    self._stt_q.put((np.concatenate(rec), needs_wake))
                else:
                    self._reject_until = now + AUDIO.reject_cooldown_s
                    if not needs_wake:
                        state.set_status(Status.IDLE)
                rec = []

    # ---------------------------------------------------------------- STT
    def _stt_loop(self) -> None:
        previous = False
        while True:
            if previous:
                self._stt_q.task_done()
            item = self._stt_q.get()
            previous = True
            if item is _WARM_UP:
                try:
                    self._ensure_stt()
                except Exception:
                    log.exception("Whisper failed to load")
                continue
            if isinstance(item, tuple):
                audio, needs_wake = item
            else:
                audio, needs_wake = item, False
            phrase = wake_phrase()
            prefix = wake_pattern(phrase)
            t0 = time.perf_counter()
            try:
                self._ensure_stt()
                segments, _info = self.stt.transcribe(
                    audio, language=AUDIO.stt_language, beam_size=3, vad_filter=True, without_timestamps=False,
                    condition_on_previous_text=False, initial_prompt=f"{phrase},",
                    no_speech_threshold=0.45, compression_ratio_threshold=2.4,
                )
                # Drop low-confidence / noise segments so other voices & TV don't become commands.
                segs = [
                    s for s in segments
                    if s.no_speech_prob <= 0.55 and s.avg_logprob >= -1.15 and len(s.text.strip()) > 0
                ]
                raw = " ".join(s.text.strip() for s in segs).strip()
                doubtful = (
                    not segs
                    or segs[0].no_speech_prob > 0.35
                    or segs[0].avg_logprob < -0.95
                )
            except Exception:
                log.exception("transcription failed")
                raw, doubtful = "", True
            # Ambient candidates are private: no UI, light, sound, or speaker learning.
            if needs_wake and (not prefix.match(raw) or doubtful or self._is_self_echo(raw)):
                self._reject_until = time.time() + 0.25
                continue
            # Validate identity before wake/interrupt or enrollment side effects.
            try:
                from voiceprint import gate
                accept, why = gate.evaluate(audio, said_wake=bool(prefix.match(raw)) and not doubtful)
            except Exception:
                log.exception("speaker verification failed")
                # Without a learned voice there is nothing to protect, so a broken filter must not make Buddy deaf.
                accept, why = not (DATA_DIR / "voiceprint.npz").exists(), "speaker verification unavailable"
            if not accept:
                log.info("voice filter dropped clip (%s)", why)
                if not needs_wake or prefix.match(raw):
                    bus.emit("toast", "I heard someone, but not the voice I learned. If that was you, choose Settings → Forget my voice.")
                self._reject_until = time.time() + AUDIO.reject_cooldown_s
                if state.status == Status.TRANSCRIBING:
                    state.set_status(Status.IDLE)
                continue
            try:
                segs = filter_speaker_segments(segs, audio, gate)
                raw = " ".join(s.text.strip() for s in segs).strip()
            except Exception:
                log.exception("segment speaker verification failed")
                raw = ""
            if not raw or (needs_wake and not prefix.match(raw)):
                self._reject_until = time.time() + AUDIO.reject_cooldown_s
                if state.status == Status.TRANSCRIBING:
                    state.set_status(Status.IDLE)
                continue
            if needs_wake:
                if self.speaker.busy:
                    self.speaker.stop()
                    bus.emit("barge_in", "wake")
                bus.emit("wake", None)
                state.set_status(Status.TRANSCRIBING)
                text = prefix.sub("", raw).strip()
                log.info(
                    "stt %.0f ms (%.1fs audio): wake %r -> %r",
                    (time.perf_counter() - t0) * 1000, audio.size / 16000, raw, text,
                )
                if len(text) < 2:
                    self.arm()
                    continue
            else:
                text = prefix.sub("", raw).strip()
                log.info("stt %.0f ms (%.1fs audio): %r", (time.perf_counter() - t0) * 1000, audio.size / 16000, text)
                if doubtful and len(text) < 12:
                    log.info("ignored weak follow-up: %r", text)
                    self._reject_until = time.time() + AUDIO.reject_cooldown_s
                    if state.status == Status.TRANSCRIBING:
                        state.set_status(Status.IDLE)
                    continue
            # Whisper invents "Thank you." etc. from noise — never act on those.
            cleaned = text.lower().strip(" .!?")
            if cleaned in HALLUCINATIONS or len(text) < 2 or self._is_self_echo(text):
                log.info("ignored junk/echo: %r", text)
                self._reject_until = time.time() + AUDIO.reject_cooldown_s
                if state.status == Status.TRANSCRIBING:
                    state.set_status(Status.IDLE)
                continue
            if _ENROLL_VOICE.search(text):
                text = _ENROLL_VOICE.sub("", text).strip(" ,.")
                if len(text) < 2:
                    text = f"Explain briefly that voice learning is active; ask me to say a few clear sentences starting with {phrase}."
            self.on_utterance(text)

    def _is_self_echo(self, heard: str) -> bool:
        """True if the transcript is (mostly) something Buddy itself just said."""
        norm = lambda s: re.sub(r"[^a-z0-9 ]+", "", s.lower()).strip()
        h = norm(heard)
        if len(h) < 4:
            return False
        recent = [norm(t) for ts, t in list(self.speaker.recent_spoken) if time.time() - ts < 30]
        if not recent:
            return False
        joined = " ".join(recent)
        best = max(difflib.SequenceMatcher(None, h, r).ratio() for r in recent)
        if h in joined or best >= AUDIO.self_echo_similarity:
            log.info("ignored self-echo: %r (similarity %.2f)", heard, best)
            return True
        return False


class AudioIO:
    def __init__(self, on_utterance: Callable[[str], None]) -> None:
        self.speaker = Speaker()
        self.listener = Listener(self.speaker, on_utterance)

    def load(self) -> None:
        self.listener.load()
        self.speaker.load()
        self.listener.start()
