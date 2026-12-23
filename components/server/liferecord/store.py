"""Where the server keeps things. One directory, easy to copy to another machine.

DATA_DIR/
  incoming/<batch>/<file>                       uploads not committed yet (dropped after 3 days)
  batches/<batch>/manifest.json                 committed, verified batches
  batches/<batch>/a-<start-ms>.aac              raw audio, deleted 24 h after transcription
  batches/<batch>/events-<hour-index>.jsonl     events from the phone
  derived/<YYYY-MM-DD>/<HH>/events-<batch>.jsonl
  derived/<YYYY-MM-DD>/<HH>/speech-a-<start>.json
  kept_audio/a-<start-ms>.aac                   audio near a mark (180 days from when it was kept, or 2000 files)
  summaries/<YYYY-MM-DD>/<HH>.md                summaries written back by the client
  photos/<YYYY-MM-DD>/<sha256>.<ext>            a photo dropped in from a phone or laptop
  photos/<YYYY-MM-DD>/<sha256>.json             sidecar for that photo (LifeDB can walk these)
  photos/index.json                             sha256 to sidecar, so a repeat upload is not stored twice
  state/heartbeats.jsonl                        recent heartbeats (last 2000)
  state/processed.json                          batch ids already split into hours
  state/marks.json                              mark timestamps (newest 10000)
  state/audio_failures.json                     per-file transcription failures, until give-up
  places.json                                   optional [{"name", "lat", "lon", "radius_m"}]
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path

BATCH_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}$")
FILE_RE = re.compile(r"^(events-[0-9]+\.jsonl|a-[0-9]+\.aac|manifest\.json)$")


@dataclass(frozen=True)
class Store:
    root: Path

    @property
    def incoming(self) -> Path:
        return self.root / "incoming"

    @property
    def batches(self) -> Path:
        return self.root / "batches"

    @property
    def derived(self) -> Path:
        return self.root / "derived"

    @property
    def kept_audio(self) -> Path:
        return self.root / "kept_audio"

    @property
    def summaries(self) -> Path:
        return self.root / "summaries"

    @property
    def photos(self) -> Path:
        return self.root / "photos"

    @property
    def state(self) -> Path:
        return self.root / "state"

    @property
    def places_file(self) -> Path:
        return self.root / "places.json"

    def ensure(self) -> None:
        for path in (self.incoming, self.batches, self.derived, self.kept_audio, self.summaries, self.photos, self.state):
            path.mkdir(parents=True, exist_ok=True)


_write_lock = threading.Lock()


def write_json_atomic(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


def append_jsonl(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(value, ensure_ascii=False) + "\n"
    with _write_lock, path.open("a", encoding="utf-8") as handle:
        handle.write(line)


def read_jsonl(path: Path):
    if not path.exists():
        return []
    items = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # a half-written last line after a crash
    return items


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def read_last_json(path: Path):
    """The last JSON object in a jsonl file, without reading the whole file."""
    if not path.exists():
        return None
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size <= 0:
        return None
    window = min(size, 2 * 1024 * 1024)
    with path.open("rb") as handle:
        handle.seek(size - window)
        data = handle.read().decode("utf-8", "replace")
    if size > window:
        data = data.split("\n", 1)[-1]
    for line in reversed(data.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None


def append_jsonl_capped(path: Path, value, keep: int) -> None:
    """Append one JSON line and, once the file is large, keep only the last `keep` lines."""
    line = json.dumps(value, ensure_ascii=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with _write_lock:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)
        _trim_jsonl_locked(path, keep)


def trim_jsonl(path: Path, keep: int) -> None:
    if not path.exists():
        return
    with _write_lock:
        _trim_jsonl_locked(path, keep)


def _trim_jsonl_locked(path: Path, keep: int) -> None:
    size = path.stat().st_size
    window = keep * 4096
    with path.open("rb") as handle:
        if size > window:
            handle.seek(size - window)
        data = handle.read().decode("utf-8", "replace")
    if size > window:
        # Drop the first, possibly cut, line. A heartbeat line is far smaller than this window.
        data = data.split("\n", 1)[-1]
    lines = [ln for ln in data.splitlines() if ln.strip()]
    if len(lines) <= keep and size <= window:
        return
    temp = path.with_name(path.name + ".tmp")
    temp.write_text("\n".join(lines[-keep:]) + "\n", encoding="utf-8")
    os.replace(temp, path)


INCOMING_KEEP_S = 3 * 24 * 3600
PART_KEEP_S = 24 * 3600


def cleanup_incoming(store: "Store", older_than_s: int = INCOMING_KEEP_S, now: float | None = None) -> None:
    """Drop uploads that were never committed, and part files left by a crashed PUT."""
    if not store.incoming.exists():
        return
    now = time.time() if now is None else now
    for directory in list(store.incoming.iterdir()):
        if not directory.is_dir():
            continue
        try:
            stale = now - directory.stat().st_mtime > older_than_s
        except OSError:
            continue
        if stale:
            shutil.rmtree(directory, ignore_errors=True)
            continue
        for part in directory.glob(".*.part"):
            try:
                if now - part.stat().st_mtime > PART_KEEP_S:
                    part.unlink()
            except OSError:
                continue


def incoming_usage(store: "Store") -> tuple[int, int]:
    """(batch directories, total file bytes) under incoming/."""
    batches = 0
    total = 0
    if not store.incoming.exists():
        return 0, 0
    for directory in store.incoming.iterdir():
        if not directory.is_dir():
            continue
        batches += 1
        for path in directory.iterdir():
            if not path.is_file():
                continue
            try:
                total += path.stat().st_size
            except OSError:
                continue
    return batches, total
