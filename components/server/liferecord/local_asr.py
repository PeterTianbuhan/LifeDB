"""Speech to text on this server with SenseVoice (sherpa-onnx), instead of a remote Whisper API.

Chosen with LIFERECORD_ASR_BACKEND=sensevoice. Compared on the owner's own recordings
(2026-11-08), SenseVoice transcribed short and quiet speech that Whisper returned empty for,
and did not invent content (Whisper turned "我爷爷是河南人" into a story about Holland).
It also costs nothing, has no rate limit, and audio never leaves the server.

  LIFERECORD_SENSEVOICE_MODEL    directory with model.int8.onnx and tokens.txt
                                 (default /opt/liferecord/models/sense-voice-zh-2024-07-17)
  LIFERECORD_ASR_LANGUAGE        zh by default. The 2025-09 model release labels Mandarin as
                                 Cantonese and drops punctuation, so use the 2024-07-17 one.
  LIFERECORD_SENSEVOICE_THREADS  1 by default, leaving the second core for the query server.

SenseVoice transcribes one utterance at a time, so the clip is cut at pauses first (Silero VAD,
the same model file vad.py uses), and each piece keeps the time it starts at.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Optional

from . import vad as vad_module

DEFAULT_MODEL_DIR = "/opt/liferecord/models/sense-voice-zh-2024-07-17"
MAX_UTTERANCE_S = 20     # SenseVoice is trained on short utterances; long ones lose words
MIN_SILENCE_S = 0.4


def has_words(text: str) -> bool:
    return any(c.isalnum() for c in text)


def clean_segments(raw: list[tuple[float, float, str]]) -> list[dict]:
    """Drops empty and punctuation-only pieces (SenseVoice says "。" for a cough)."""
    kept = []
    for start, end, text in raw:
        text = text.strip()
        if has_words(text):
            kept.append({"start": round(start, 3), "end": round(end, 3), "text": text})
    return kept


class SenseVoice:
    def __init__(self, model_dir: str, vad_model: str, language: str = "zh", threads: int = 1):
        import sherpa_onnx  # optional dependency, only with this backend

        directory = Path(model_dir)
        self.recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(directory / "model.int8.onnx"), tokens=str(directory / "tokens.txt"),
            language=language, use_itn=True, num_threads=threads)
        config = sherpa_onnx.VadModelConfig()
        config.silero_vad.model = vad_model
        config.silero_vad.min_silence_duration = MIN_SILENCE_S
        config.silero_vad.max_speech_duration = MAX_UTTERANCE_S
        config.sample_rate = vad_module.SAMPLE_RATE
        self.vad_config = config
        self.sherpa = sherpa_onnx
        self._lock = threading.Lock()

    def __call__(self, path: Path) -> list[dict]:
        pcm = vad_module.decode_pcm(path)
        rate = vad_module.SAMPLE_RATE
        with self._lock:
            detector = self.sherpa.VoiceActivityDetector(self.vad_config, buffer_size_in_seconds=len(pcm) / rate + 10)
            for start in range(0, len(pcm), vad_module.WINDOW):
                detector.accept_waveform(pcm[start:start + vad_module.WINDOW])
            detector.flush()
            raw = []
            while not detector.empty():
                piece = detector.front
                stream = self.recognizer.create_stream()
                stream.accept_waveform(rate, piece.samples)
                self.recognizer.decode_stream(stream)
                raw.append((piece.start / rate, (piece.start + len(piece.samples)) / rate, stream.result.text))
                detector.pop()
        return clean_segments(raw)


def from_env() -> Optional[SenseVoice]:
    model_dir = os.environ.get("LIFERECORD_SENSEVOICE_MODEL", DEFAULT_MODEL_DIR)
    vad_model = os.environ.get("LIFERECORD_VAD_MODEL", vad_module.DEFAULT_MODEL)
    for needed in (Path(model_dir) / "model.int8.onnx", Path(model_dir) / "tokens.txt", Path(vad_model)):
        if not needed.is_file():
            raise SystemExit(f"LIFERECORD_ASR_BACKEND=sensevoice but {needed} is missing (install separately)")
    return SenseVoice(model_dir, vad_model, os.environ.get("LIFERECORD_ASR_LANGUAGE") or "zh",
                      int(os.environ.get("LIFERECORD_SENSEVOICE_THREADS") or 1))
