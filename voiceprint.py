"""Lock listening onto one voice (targeted speaker filter).

Each finished utterance is embedded with a speaker encoder (Resemblyzer) and
compared with the voice that has been saying the wake word. Other speakers are
dropped before they become a command. The print is learned from the first few
accepted wake-word clips and saved in ``data/voiceprint.npz``.
"""
from __future__ import annotations

import logging
import threading

import numpy as np

from config import AUDIO, DATA_DIR

log = logging.getLogger("jarvis.voice")

_PATH = DATA_DIR / "voiceprint.npz"
_DIM = 256


class VoiceGate:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._encoder = None
        self.samples = np.zeros((0, _DIM), np.float32)
        self.centroid = np.zeros(_DIM, np.float32)
        self._load()

    def _model(self):
        if self._encoder is None:
            from resemblyzer import VoiceEncoder

            self._encoder = VoiceEncoder(device="cpu")
            log.info("speaker encoder ready")
        return self._encoder

    def _load(self) -> None:
        if not _PATH.exists():
            return
        try:
            data = np.load(_PATH)
            samples = np.asarray(data["samples"], dtype=np.float32)
            centroid = np.asarray(data["centroid"], dtype=np.float32)
            if samples.ndim != 2 or samples.shape[1] != _DIM or centroid.shape != (_DIM,):
                log.info("old voice print ignored")
                return
            self.samples, self.centroid = samples, centroid
            log.info("voice print loaded (%d samples)", len(self.samples))
        except Exception:
            log.warning("voice print unreadable; will relearn")

    def _save(self) -> None:
        try:
            np.savez(_PATH, samples=self.samples, centroid=self.centroid)
        except Exception:
            log.warning("could not save voice print")

    @property
    def ready(self) -> bool:
        return len(self.samples) >= AUDIO.voice_enroll_samples

    def reset(self) -> None:
        with self._lock:
            self.samples = np.zeros((0, _DIM), np.float32)
            self.centroid = np.zeros(_DIM, np.float32)
            if _PATH.exists():
                _PATH.unlink()
        log.info("voice print cleared")

    def embed(self, audio: np.ndarray) -> np.ndarray | None:
        if audio is None or audio.size < int(AUDIO.sample_rate * 0.4):
            return None
        wav = np.asarray(audio, dtype=np.float32).reshape(-1)
        peak = float(np.max(np.abs(wav))) or 1.0
        wav = wav / peak
        emb = np.asarray(self._model().embed_utterance(wav), dtype=np.float32)
        emb = emb / (float(np.linalg.norm(emb)) + 1e-6)
        if emb.shape != (_DIM,):
            return None
        return emb

    def _sim(self, emb: np.ndarray) -> float:
        if float(np.linalg.norm(self.centroid)) < 1e-6:
            return 0.0
        return float(np.dot(self.centroid, emb))

    def _add(self, emb: np.ndarray) -> None:
        self.samples = np.concatenate([self.samples, emb.reshape(1, -1)], axis=0)[-12:]
        self.centroid = self.samples.mean(axis=0)
        n = float(np.linalg.norm(self.centroid)) or 1.0
        self.centroid = (self.centroid / n).astype(np.float32)
        self._save()

    def matches(self, audio: np.ndarray) -> bool:
        """Check a transcript segment without learning from potentially mixed audio."""
        emb = self.embed(audio)
        with self._lock:
            return emb is not None and self._sim(emb) >= AUDIO.voice_match_min

    def evaluate(self, audio: np.ndarray, said_wake: bool) -> tuple[bool, str]:
        """Return (accept, reason). Wake-word clips from the target voice enroll the print."""
        emb = self.embed(audio)
        if emb is None:
            return False, "too_short"
        with self._lock:
            n = len(self.samples)
            sim = self._sim(emb)
            if n < AUDIO.voice_enroll_samples:
                if said_wake and (n == 0 or sim >= AUDIO.voice_match_learning):
                    self._add(emb)
                    log.info("voice enroll %d/%d", len(self.samples), AUDIO.voice_enroll_samples)
                    return True, "enrolling"
                if n >= 1 and sim >= AUDIO.voice_match_learning:
                    return True, f"learning sim={sim:.2f}"
                log.info("ignored other voice while learning (sim %.2f)", sim)
                return False, f"learning_reject sim={sim:.2f}"
            if sim >= AUDIO.voice_match_min:
                if sim >= 0.86:
                    self.centroid = 0.92 * self.centroid + 0.08 * emb
                    nrm = float(np.linalg.norm(self.centroid)) or 1.0
                    self.centroid = (self.centroid / nrm).astype(np.float32)
                return True, f"match sim={sim:.2f}"
            log.info("ignored other voice (sim %.2f < %.2f)", sim, AUDIO.voice_match_min)
            return False, f"reject sim={sim:.2f}"


gate = VoiceGate()
