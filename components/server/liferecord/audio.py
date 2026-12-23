"""Read short clips from committed LifeRecord AAC files without using ASR."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import subprocess

BEIJING = timezone(timedelta(hours=8))
MAX_SECONDS = 60
# Android rotates each file after 5 minutes. Allow for the last AAC frames.
LOOKBACK_MS = 310_000
RATE = 16_000
BYTES_MS = RATE * 2 // 1000


def window(start, seconds):
    """Accept a Beijing wall clock time, never a path or an ffmpeg expression."""
    if not isinstance(start, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}", start):
        raise ValueError("expected YYYY-MM-DDTHH:MM:SS (Beijing)")
    begin = datetime.fromisoformat(start).replace(tzinfo=BEIJING)
    if not re.fullmatch(r"[0-9]{1,2}", str(seconds)) or not 1 <= int(seconds) <= MAX_SECONDS:
        raise ValueError(f"seconds must be 1..{MAX_SECONDS}")
    return int(begin.timestamp()) * 1000, int(seconds)


def sources(root, start, end):
    # A kept recording can still be present in its original batch.
    found = {}
    for kind, pattern in (("kept_audio", "a-*.aac"), ("batches", "*/a-*.aac")):
        folder = root / kind
        if folder.is_symlink():
            continue
        for path in folder.glob(pattern):
            if kind == "batches" and not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}", path.parent.name):
                continue
            if not re.fullmatch(r"a-[0-9]{13}\.aac", path.name):
                continue
            t = int(path.stem[2:])
            if not start - LOOKBACK_MS < t < end or path.parent.is_symlink() or path.is_symlink():
                continue
            if path.is_file() and 0 < path.stat().st_size <= 16 * 1024 * 1024:
                found[t] = path
    if len(found) > 16:
        raise RuntimeError("too many overlapping files")
    return sorted(found.items())


def ffmpeg(data, *args):
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror", *args, "pipe:1"],
        input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=12,
    ).stdout


def clip(root, start_ms, seconds, read=Path.read_bytes):
    """Return MP3 and ranges missing from the requested window in milliseconds."""
    if type(seconds) is not int or not 1 <= seconds <= MAX_SECONDS:
        raise ValueError("invalid duration")
    duration = seconds * 1000
    pcm = bytearray(duration * BYTES_MS)
    cursor = 0
    gaps = []
    for t, path in sources(root, start_ms, start_ms + duration):
        offset = max(cursor, t - start_ms)
        if offset >= duration:
            break
        try:
            samples = ffmpeg(read(path), "-f", "aac", "-i", "pipe:0",
                             "-ss", str((start_ms + offset - t) / 1000),
                             "-t", str((duration - offset) / 1000),
                             "-ac", "1", "-ar", str(RATE), "-f", "s16le")
        except FileNotFoundError:
            if path.exists():
                raise
            continue  # expired during lookup
        length = min(len(samples) // BYTES_MS, duration - offset)
        if length:
            if offset > cursor:
                gaps.append((cursor, offset))
            cursor = offset + length
            pcm[offset * BYTES_MS:cursor * BYTES_MS] = samples[:length * BYTES_MS]
    if not cursor:
        raise LookupError("no recorded audio in this window")
    if cursor < duration:
        gaps.append((cursor, duration))
    mp3 = ffmpeg(pcm, "-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", "pipe:0",
                 "-c:a", "libmp3lame", "-b:a", "48k", "-f", "mp3")
    return mp3, gaps
