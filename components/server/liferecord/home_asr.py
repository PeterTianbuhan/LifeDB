"""Receive only derived Qwen text from a separately configured worker on stdin."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile

from . import defaults
from .processor import Processor, adts_duration_ms, audio_start_ms
from .store import BATCH_RE, Store


def accept(processor, item):
    batch, name = item["batch"], item["file"]
    if not BATCH_RE.fullmatch(batch) or not re.fullmatch(r"a-[0-9]{13}\.aac", name):
        raise ValueError("bad audio name")
    audio = processor.store.batches / batch / name
    if audio.parent.is_symlink() or audio.is_symlink() or not audio.is_file():
        raise ValueError("missing committed audio")
    if hashlib.sha256(audio.read_bytes()).hexdigest() != item["sha256"]:
        raise ValueError("wrong audio digest")
    dest = processor._speech_path(audio)
    if dest.exists():
        return False
    start, duration = audio_start_ms(name), adts_duration_ms(audio)
    segments = item["segments"]
    if not duration or not isinstance(segments, list) or len(segments) > 1600:
        raise ValueError("invalid transcript")
    end = 0
    lines = []
    for segment in segments:
        a, b, text = segment["start_ms"], segment["end_ms"], segment["text"]
        if (type(a) is not int or type(b) is not int or not end <= a < b <= duration + 100
                or not isinstance(text, str) or not text.strip() or len(text) > 8192):
            raise ValueError("invalid speech segment")
        end = b
        lines.append({"t": start + a, "end": start + b, "text": text.strip()})
    payload = {"t": start, "file": name, "duration_ms": duration, "model": "Qwen3-ASR-1.7B",
               "language": "auto", "audio_sha256": item["sha256"], "segments": lines,
               "text": "".join(row["text"] for row in lines)}
    if not lines:
        payload["skipped"] = "no speech recognized"

    # A complete file is the signal used by the existing 24-hour retention job.
    # A retry or a late answer must never replace a previously published file.
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".qwen-", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(json.dumps(payload, ensure_ascii=False).encode("utf8"))
            f.flush()
            os.fchmod(f.fileno(), 0o640)
            os.fsync(f.fileno())
            os.link(tmp, dest)
        except FileExistsError:
            return False
        finally:
            tmp.unlink(missing_ok=True)
    return True


def main():
    body = sys.stdin.buffer.read(4 * 1024**2 + 1)
    if len(body) > 4 * 1024**2:
        raise ValueError("oversized transcript")
    items = json.loads(body)
    if not isinstance(items, list) or not 1 <= len(items) <= 24:
        raise ValueError("invalid batch")
    processor = Processor(Store(Path(os.environ.get("LIFERECORD_DATA", defaults.DATA))))
    created = errors = 0
    for item in items:
        try:
            created += int(accept(processor, item))
        except (ValueError, TypeError, KeyError, OSError):
            errors += 1
    print(json.dumps({"created": created, "errors": errors}))


if __name__ == "__main__":
    main()
