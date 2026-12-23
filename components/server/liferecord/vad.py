"""Finds the stretches of an audio file where someone is talking (Silero VAD, ONNX).

Only those stretches go to transcription. Fan, traffic and keyboard noise never reach Whisper,
which otherwise invents subtitles for them, and the free transcription quota (8 hours a day on
Groq) goes much further.

Optional: needs numpy, onnxruntime and the model file. Without
them `load()` returns None and whole files are transcribed, as before.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional

log = logging.getLogger("liferecord.vad")

SAMPLE_RATE = 16_000
WINDOW = 512           # 32 ms, what Silero v5 expects at 16 kHz
CONTEXT = 64           # samples of the previous window prepended to each input
THRESHOLD = 0.5
NEG_THRESHOLD = 0.35   # once talking, stay "talking" until the probability drops below this
MIN_SPEECH_S = 0.25
MIN_SILENCE_S = 0.6
PAD_S = 0.25
MERGE_GAP_S = 1.0      # regions closer than this are joined, so a sentence is not cut in two

DEFAULT_MODEL = "/opt/liferecord/models/silero_vad.onnx"


class Vad:
    def __init__(self, model_path: str):
        import numpy as np
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self.np = np
        self.session = ort.InferenceSession(model_path, sess_options=options, providers=["CPUExecutionProvider"])

    def probabilities(self, pcm) -> list[float]:
        np = self.np
        state = np.zeros((2, 1, 128), dtype=np.float32)
        context = np.zeros((1, CONTEXT), dtype=np.float32)
        sr = np.array(SAMPLE_RATE, dtype=np.int64)
        probs: list[float] = []
        for start in range(0, len(pcm) - WINDOW + 1, WINDOW):
            chunk = pcm[start:start + WINDOW].reshape(1, WINDOW)
            x = np.concatenate([context, chunk], axis=1)
            out, state = self.session.run(None, {"input": x, "state": state, "sr": sr})
            context = chunk[:, -CONTEXT:]
            probs.append(float(out[0][0]))
        return probs

    def regions(self, pcm) -> list[tuple[float, float]]:
        """Speech regions in seconds, padded and merged."""
        step = WINDOW / SAMPLE_RATE
        raw: list[list[float]] = []
        talking = False
        start = 0.0
        silence_since: Optional[float] = None
        for index, p in enumerate(self.probabilities(pcm)):
            t = index * step
            if not talking and p >= THRESHOLD:
                talking, start, silence_since = True, t, None
            elif talking:
                if p >= NEG_THRESHOLD:
                    silence_since = None
                elif silence_since is None:
                    silence_since = t
                elif t - silence_since >= MIN_SILENCE_S:
                    raw.append([start, silence_since])
                    talking = False
        if talking:
            raw.append([start, len(pcm) / SAMPLE_RATE])
        total = len(pcm) / SAMPLE_RATE
        merged: list[list[float]] = []
        for begin, end in raw:
            if end - begin < MIN_SPEECH_S:
                continue
            begin, end = max(0.0, begin - PAD_S), min(total, end + PAD_S)
            if merged and begin - merged[-1][1] <= MERGE_GAP_S:
                merged[-1][1] = end
            else:
                merged.append([begin, end])
        return [(round(b, 3), round(e, 3)) for b, e in merged]


def load(model_path: Optional[str] = None) -> Optional[Vad]:
    path = model_path or os.environ.get("LIFERECORD_VAD_MODEL", DEFAULT_MODEL)
    if not Path(path).is_file():
        log.warning("no VAD model at %s: whole files are transcribed", path)
        return None
    try:
        return Vad(path)
    except ImportError:
        log.warning("numpy/onnxruntime missing: whole files are transcribed")
        return None


def decode_pcm(audio: Path):
    """Any audio file → 16 kHz mono float32 numpy array (needs ffmpeg and numpy)."""
    import numpy as np

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise RuntimeError("ffmpeg not found")
    raw = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(audio), "-f", "s16le", "-ac", "1",
         "-ar", str(SAMPLE_RATE), "-"],
        check=True, capture_output=True, timeout=300,
    ).stdout
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def write_m4a(pcm, regions: list[tuple[float, float]], target: Path, gap_s: float = 0.5) -> list[tuple[float, float]]:
    """Writes only the speech regions, joined with short silences, as AAC in .m4a.

    Returns, for each region, (offset in the new file, offset in the original) in seconds,
    so transcript timestamps can be mapped back to the time they were said.
    """
    return join_m4a([(pcm[int(b * SAMPLE_RATE):int(e * SAMPLE_RATE)], b) for b, e in regions], target, gap_s)


def join_m4a(pieces: list, target: Path, gap_s: float = 0.5) -> list[tuple[float, float]]:
    """Writes `(samples, origin)` pieces one after another with short silences between them.

    `origin` is any time in seconds the caller wants back (an offset, or an absolute time when
    pieces come from several files). Returns (offset in the new file, origin) for each piece.
    """
    import numpy as np

    joined_pieces = []
    mapping: list[tuple[float, float]] = []
    cursor = 0.0
    gap = np.zeros(int(gap_s * SAMPLE_RATE), dtype=np.float32)
    for piece, origin in pieces:
        mapping.append((cursor, origin))
        joined_pieces.extend([piece, gap])
        cursor += len(piece) / SAMPLE_RATE + gap_s
    pieces = joined_pieces
    joined = (np.clip(np.concatenate(pieces), -1, 1) * 32767).astype(np.int16).tobytes()
    subprocess.run(
        [shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "s16le",
         "-ar", str(SAMPLE_RATE), "-ac", "1", "-i", "-", "-c:a", "aac", "-b:a", "32k", str(target)],
        input=joined, check=True, timeout=300,
    )
    return mapping


def to_original(mapping: list[tuple[float, float]], t: float) -> float:
    """A time in the joined file → the time in the original file."""
    chosen = mapping[0]
    for entry in mapping:
        if entry[0] <= t:
            chosen = entry
    return chosen[1] + (t - chosen[0])
