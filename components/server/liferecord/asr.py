"""Speech to text through any OpenAI-compatible /audio/transcriptions endpoint.

Works with OpenAI (whisper-1, gpt-4o-transcribe), Groq (whisper-large-v3) and self-hosted
whisper servers that copy the same API. Configured with environment variables:

  LIFERECORD_ASR_BASE_URL   e.g. https://api.openai.com/v1  or  https://api.groq.com/openai/v1
  LIFERECORD_ASR_API_KEY
  LIFERECORD_ASR_MODEL      e.g. whisper-1, gpt-4o-transcribe, whisper-large-v3
  LIFERECORD_ASR_LANGUAGE   optional, e.g. zh
  LIFERECORD_ASR_PROMPT     optional hint, e.g. names and terms you use often

Without LIFERECORD_ASR_BASE_URL transcription is off and audio is kept until it is turned on.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

class RateLimited(Exception):
    """The service said 429: stop sending for this round."""

    def __init__(self, retry_after_s: float):
        super().__init__(f"rate limited, retry after {retry_after_s:.0f} s")
        self.retry_after_s = retry_after_s


# Takes an audio file, returns segments: [{"start": seconds, "end": seconds, "text": ...}].
# (A plain string is accepted too and treated as one segment at 0, for simple fakes in tests.)
Transcriber = Callable[[Path], object]


@dataclass(frozen=True)
class AsrConfig:
    base_url: str
    api_key: str
    model: str
    language: str = ""
    prompt: str = ""

    @staticmethod
    def from_env() -> Optional["AsrConfig"]:
        base = os.environ.get("LIFERECORD_ASR_BASE_URL", "").rstrip("/")
        if not base:
            return None
        return AsrConfig(
            base_url=base,
            api_key=os.environ.get("LIFERECORD_ASR_API_KEY", ""),
            model=os.environ.get("LIFERECORD_ASR_MODEL", "whisper-1"),
            language=os.environ.get("LIFERECORD_ASR_LANGUAGE", ""),
            prompt=os.environ.get("LIFERECORD_ASR_PROMPT", ""),
        )


def make_transcriber(config: Optional[AsrConfig]) -> Optional[Transcriber]:
    if config is None:
        return None

    def transcribe(path: Path) -> list[dict]:
        if path.suffix != ".aac":
            return _post(config, path)
        with tempfile.TemporaryDirectory() as temp:
            return _post(config, remux_to_m4a(path, Path(temp) / (path.stem + ".m4a")))

    return transcribe


def remux_to_m4a(aac_path: Path, target: Path) -> Path:
    """ADTS .aac → .m4a without re-encoding; most transcription APIs do not accept raw ADTS."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return aac_path
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(aac_path), "-c:a", "copy", str(target)],
        check=True,
        timeout=120,
    )
    return target


# Whisper invents these on silence or noise (it was trained on subtitled videos).
HALLUCINATIONS = ("谢谢观看", "下次见", "请不吝点赞", "订阅", "转发", "打赏", "明镜与点点", "字幕由", "字幕提供",
                  "感谢收看", "感谢观看", "请勿模仿", "Amara.org", "优优独播剧场", "YoYo Television")
NO_SPEECH_PROB = 0.5
MIN_AVG_LOGPROB = -1.0
MAX_COMPRESSION_RATIO = 2.4


def clean_transcript(payload: dict, prompt: str = "") -> list[dict]:
    """Keeps the segments Whisper is confident are speech; drops invented subtitles and prompt echoes.

    The first live hour was room noise and came back as the prompt repeated ten times plus
    "请不吝点赞 订阅 转发". With verbose_json each segment carries no_speech_prob and avg_logprob.
    """
    segments = payload.get("segments")
    if segments is None:  # models without verbose_json (gpt-4o-transcribe) return plain text
        segments = [{"text": payload.get("text", "")}]
    prompt_chars = {c for c in prompt if c.isalnum()}
    kept: list[dict] = []
    for segment in segments:
        text = str(segment.get("text", "")).strip()
        if not text:
            continue
        if segment.get("no_speech_prob", 0) > NO_SPEECH_PROB or segment.get("avg_logprob", 0) < MIN_AVG_LOGPROB \
                or segment.get("compression_ratio", 0) > MAX_COMPRESSION_RATIO:
            continue
        if any(phrase in text for phrase in HALLUCINATIONS):
            continue
        chars = [c for c in text if c.isalnum()]
        if prompt_chars and chars and sum(c in prompt_chars for c in chars) >= 0.6 * len(chars):
            continue  # the prompt read back, e.g. "简体中文是简体中文的普通话"
        if kept and kept[-1]["text"] == text:
            continue
        kept.append({"start": float(segment.get("start", 0.0)), "end": float(segment.get("end", 0.0)), "text": text})
    return kept


def segments_text(segments: list[dict]) -> str:
    return "".join(segment["text"] for segment in segments)


def _post(config: AsrConfig, audio: Path) -> list[dict]:
    boundary = uuid.uuid4().hex
    verbose = not config.model.startswith("gpt-4o")
    fields = {"model": config.model, "response_format": "verbose_json" if verbose else "json"}
    if config.language:
        fields["language"] = config.language
    if config.prompt:
        fields["prompt"] = config.prompt
    body = bytearray()
    for name, value in fields.items():
        body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()
    content_type = "audio/mp4" if audio.suffix == ".m4a" else "audio/aac"
    body += (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{audio.name}\"\r\n"
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode()
    body += audio.read_bytes()
    body += f"\r\n--{boundary}--\r\n".encode()
    request = urllib.request.Request(
        f"{config.base_url}/audio/transcriptions",
        data=bytes(body),
        method="POST",
        headers={
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            # Groq sits behind Cloudflare, which rejects Python's default User-Agent (error 1010).
            "User-Agent": "liferecord/2",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code == 429:
            try:
                wait = float(error.headers.get("retry-after") or 60)
            except ValueError:
                wait = 60.0
            raise RateLimited(wait) from None
        raise
    return clean_transcript(payload, config.prompt)
