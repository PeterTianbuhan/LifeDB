"""Turns committed batches into an hour-by-hour timeline, transcribes audio, deletes old raw audio.

Everything here is idempotent: a batch or audio file processed twice gives the same result, so a
crash in the middle is fixed by running again.
"""
from __future__ import annotations

import json
import logging
import shutil
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from . import vad as vad_module
from .asr import RateLimited, Transcriber
from .photos import cleanup_photo_parts
from .store import Store, cleanup_incoming, read_json, read_jsonl, write_json_atomic

log = logging.getLogger("liferecord.processor")

RAW_AUDIO_RETENTION_S = 24 * 3600
MARK_BEFORE_S = 120
MARK_AFTER_S = 60
MIN_TRANSCRIBE_MS = 800
# The phone cuts a new file after 1.5 s of quiet, so one conversation arrives as many small files.
# Speech from files less than this far apart goes to transcription as one request: far fewer
# requests (Groq's free tier allows about 20 a minute), and Whisper gets whole sentences.
GROUP_GAP_S = 120
GROUP_MAX_SPEECH_S = 600
REQUEST_SPACING_S = 3.5
# A bad file is retried until both of these are true, then marked so _cleanup_audio can delete it.
# The age gate is what keeps a transcription outage from throwing the day away.
AUDIO_GIVE_UP_ATTEMPTS = 8
AUDIO_GIVE_UP_AGE_S = 3 * 24 * 3600
MARK_KEEP_MAX = 10_000
KEPT_AUDIO_KEEP_S = 180 * 24 * 3600
KEPT_AUDIO_MAX = 2_000


class _Talk:
    """An audio file with speech in it, waiting for transcription."""

    def __init__(self, audio: Path, start: int, duration: int, speech: Path, pieces: list, speech_ms: int):
        self.audio, self.start, self.duration, self.speech = audio, start, duration, speech
        self.pieces = pieces  # [(samples, absolute start in seconds)]
        self.speech_ms = speech_ms


def group_talks(talks: list, gap_s: float = GROUP_GAP_S, max_speech_s: float = GROUP_MAX_SPEECH_S) -> list[list]:
    groups: list[list] = []
    for talk in talks:
        if groups:
            last = groups[-1]
            near = talk.start - (last[-1].start + last[-1].duration) <= gap_s * 1000
            if near and sum(t.speech_ms for t in last) + talk.speech_ms <= max_speech_s * 1000:
                last.append(talk)
                continue
        groups.append([talk])
    return groups


def adts_duration_ms(path: Path) -> int:
    """Each AAC-LC file has one rate. Read it from ADTS, including older 16 kHz recordings."""
    rates = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350)
    data = path.read_bytes()
    frames = 0
    index = None
    offset = 0
    while offset + 7 <= len(data):
        if data[offset] != 0xFF or (data[offset + 1] & 0xF0) != 0xF0:
            break
        length = ((data[offset + 3] & 0x03) << 11) | (data[offset + 4] << 3) | ((data[offset + 5] & 0xE0) >> 5)
        frequency = (data[offset + 2] >> 2) & 15
        if (length < 7 or offset + length > len(data) or frequency >= len(rates)
                or (index is not None and index != frequency)):
            break
        index = frequency
        frames += 1 + (data[offset + 6] & 3)
        offset += length
    return frames * 1024 * 1000 // rates[index] if index is not None else 0


def audio_start_ms(name: str) -> Optional[int]:
    if name.startswith("a-") and name.endswith(".aac"):
        try:
            return int(name[2:-4])
        except ValueError:
            return None
    return None


def _as_segments(result) -> list[dict]:
    if isinstance(result, str):
        return [{"start": 0.0, "text": result}] if result else []
    return list(result)


class Processor:
    def __init__(self, store: Store, tz: str = "Asia/Shanghai", transcriber: Optional[Transcriber] = None,
                 vad: Optional["vad_module.Vad"] = None):
        self.store = store
        self.tz = ZoneInfo(tz)
        self.transcriber = transcriber
        self.vad = vad
        self._lock = threading.Lock()
        self._last_request = 0.0
        self.spacing_s = REQUEST_SPACING_S

    # ---- paths -------------------------------------------------------------------------------

    def hour_key(self, t_ms: int) -> tuple[str, str]:
        local = datetime.fromtimestamp(t_ms / 1000, self.tz)
        return local.strftime("%Y-%m-%d"), local.strftime("%H")

    def hour_dir(self, date: str, hour: str) -> Path:
        return self.store.derived / date / hour

    def hour_range_ms(self, date: str, hour: str) -> tuple[int, int]:
        start = datetime.strptime(f"{date} {hour}", "%Y-%m-%d %H").replace(tzinfo=self.tz)
        return int(start.timestamp() * 1000), int((start + timedelta(hours=1)).timestamp() * 1000)

    # ---- main entry --------------------------------------------------------------------------

    def run_once(self) -> None:
        with self._lock:
            processed = set(read_json(self.store.state / "processed.json", []))
            batches = sorted(p for p in self.store.batches.iterdir() if p.is_dir())
            # Events first (fast), so a slow transcription never delays the timeline.
            for batch in batches:
                if batch.name not in processed:
                    self._split_events(batch)
                    processed.add(batch.name)
                    write_json_atomic(self.store.state / "processed.json", sorted(processed))
            self._transcribe_audio(batches)
            self._cleanup_audio()
            self._housekeeping()

    # ---- events ------------------------------------------------------------------------------

    def _split_events(self, batch: Path) -> None:
        by_hour: dict[tuple[str, str], list[dict]] = {}
        marks = set(read_json(self.store.state / "marks.json", []))
        for events_file in sorted(batch.glob("events-*.jsonl")):
            for event in read_jsonl(events_file):
                t = event.get("t")
                if not isinstance(t, (int, float)):
                    continue
                by_hour.setdefault(self.hour_key(int(t)), []).append(event)
                if event.get("type") == "mark":
                    marks.add(int(t))
        for (date, hour), events in by_hour.items():
            target = self.hour_dir(date, hour) / f"events-{batch.name}.jsonl"
            target.parent.mkdir(parents=True, exist_ok=True)
            events.sort(key=lambda e: e["t"])
            target.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events), encoding="utf-8")
        write_json_atomic(self.store.state / "marks.json", self._bounded_marks(marks))

    # ---- audio -------------------------------------------------------------------------------

    def _speech_path(self, audio: Path) -> Optional[Path]:
        start = audio_start_ms(audio.name)
        if start is None:
            return None
        date, hour = self.hour_key(start)
        return self.hour_dir(date, hour) / f"speech-{audio.stem}.json"

    def _transcribe(self, path: Path):
        """One request to the transcription service, spaced out so a backlog is not sent all at once."""
        wait = self._last_request + self.spacing_s - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            return _as_segments(self.transcriber(path))
        finally:
            self._last_request = time.monotonic()

    def _transcribe_audio(self, batches: list[Path]) -> None:
        pending = []
        for batch in batches:
            for audio in sorted(batch.glob("a-*.aac")):
                speech = self._speech_path(audio)
                if speech is None or speech.exists():
                    continue
                start = audio_start_ms(audio.name)
                duration = adts_duration_ms(audio)
                if duration < MIN_TRANSCRIBE_MS:
                    self._save_speech(audio, speech, {"t": start, "duration_ms": duration, "text": "", "skipped": "too short"})
                    continue
                if self.transcriber is not None:
                    pending.append((audio, start, duration, speech))
        pending.sort(key=lambda item: item[1])
        if self.vad is None:
            self._transcribe_whole(pending)
            return

        # Find the speech in every file first (local, no quota), then send nearby speech together.
        talks: list[_Talk] = []
        for audio, start, duration, speech in pending:
            base = {"t": start, "duration_ms": duration, "file": audio.name}
            try:
                pcm = vad_module.decode_pcm(audio)
                regions = self.vad.regions(pcm)
            except Exception as error:
                log.warning("speech detection failed for %s: %s", audio.name, error)
                self._note_audio_failure(audio, start, duration, speech)
                continue
            if not regions:
                self._save_speech(audio, speech, {**base, "text": "", "speech_ms": 0, "skipped": "no speech"})
                continue
            rate = vad_module.SAMPLE_RATE
            pieces = [(pcm[int(b * rate):int(e * rate)], start / 1000 + b) for b, e in regions]
            speech_ms = int(sum(e - b for b, e in regions) * 1000)
            talks.append(_Talk(audio, start, duration, speech, pieces, speech_ms))
        for group in group_talks(talks):
            try:
                self._transcribe_group(group)
            except RateLimited as error:
                log.warning("transcription paused: %s", error)
                return
            except Exception as error:  # network, bad file: try again next round
                log.warning("transcription failed for %s: %s", group[0].audio.name, error)
                for talk in group:
                    self._note_audio_failure(talk.audio, talk.start, talk.duration, talk.speech)

    def _transcribe_whole(self, pending: list) -> None:
        for audio, start, duration, speech in pending:
            try:
                segments = self._transcribe(audio)
            except RateLimited as error:
                log.warning("transcription paused: %s", error)
                return
            except Exception as error:
                log.warning("transcription failed for %s: %s", audio.name, error)
                self._note_audio_failure(audio, start, duration, speech)
                continue
            self._save_speech(audio, speech, {
                "t": start, "duration_ms": duration, "file": audio.name,
                "text": "".join(s["text"] for s in segments),
                "segments": [{"t": start + int(s["start"] * 1000), "text": s["text"]} for s in segments]})

    def _transcribe_group(self, group: list) -> None:
        """Only the talking stretches are sent, and every line gets the time it was said."""
        pieces, owners = [], []
        for index, talk in enumerate(group):
            pieces.extend(talk.pieces)
            owners.extend([index] * len(talk.pieces))
        with tempfile.TemporaryDirectory() as temp:
            clip = Path(temp) / f"{group[0].audio.stem}-speech.m4a"
            mapping = vad_module.join_m4a(pieces, clip)
            segments = self._transcribe(clip)
        lines: list[list[dict]] = [[] for _ in group]
        for segment in segments:
            slot = max((i for i, entry in enumerate(mapping) if entry[0] <= segment["start"]), default=0)
            offset, origin = mapping[slot]
            lines[owners[slot]].append({"t": int((origin + segment["start"] - offset) * 1000), "text": segment["text"]})
        for talk, own in zip(group, lines):
            result = {"t": talk.start, "duration_ms": talk.duration, "file": talk.audio.name,
                      "text": "".join(line["text"] for line in own), "speech_ms": talk.speech_ms, "segments": own}
            if len(group) > 1:
                result["sent_with"] = len(group)
            self._save_speech(talk.audio, talk.speech, result)

    def _marked(self, start_ms: int, duration_ms: int) -> bool:
        marks = read_json(self.store.state / "marks.json", [])
        end_ms = start_ms + duration_ms
        return any(mark - MARK_BEFORE_S * 1000 <= end_ms and start_ms <= mark + MARK_AFTER_S * 1000 for mark in marks)

    def _cleanup_audio(self) -> None:
        """Raw audio is deleted 24 h after it was transcribed, except around marked moments.

        The delay matters: a mark can arrive in a later batch than the audio before it.
        """
        now = time.time()
        for audio in self.store.batches.glob("*/a-*.aac"):
            speech = self._speech_path(audio)
            if speech is None or not speech.exists():
                continue
            if now - speech.stat().st_mtime < RAW_AUDIO_RETENTION_S:
                continue
            start = audio_start_ms(audio.name) or 0
            if self._marked(start, adts_duration_ms(audio)):
                self.store.kept_audio.mkdir(parents=True, exist_ok=True)
                shutil.move(str(audio), self.store.kept_audio / audio.name)
            else:
                audio.unlink()

    def _save_speech(self, audio: Path, speech: Path, payload: dict) -> None:
        write_json_atomic(speech, payload)
        self._clear_audio_failure(audio)

    def _failure_path(self) -> Path:
        return self.store.state / "audio_failures.json"

    def _failure_counts(self) -> dict:
        counts = read_json(self._failure_path(), {})
        return counts if isinstance(counts, dict) else {}

    def _write_failures(self, counts: dict) -> None:
        path = self._failure_path()
        if counts:
            write_json_atomic(path, counts)
        elif path.exists():
            path.unlink()

    def _failure_key(self, audio: Path) -> str:
        return f"{audio.parent.name}/{audio.name}"

    def _note_audio_failure(self, audio: Path, start: int, duration: int, speech: Path) -> None:
        """Count a VAD or transcription failure. Give up once it is both repeated and old."""
        counts = self._failure_counts()
        key = self._failure_key(audio)
        previous = counts.get(key, 0)
        count = previous + 1 if isinstance(previous, int) and not isinstance(previous, bool) else 1
        try:
            age = time.time() - audio.stat().st_mtime
        except OSError:
            age = 0
        if count >= AUDIO_GIVE_UP_ATTEMPTS and age >= AUDIO_GIVE_UP_AGE_S:
            counts.pop(key, None)
            write_json_atomic(speech, {
                "t": start, "duration_ms": duration, "file": audio.name, "text": "", "skipped": "failed"})
            log.warning("giving up on %s after %s failures", key, count)
        else:
            counts[key] = count
        self._write_failures(counts)

    def _clear_audio_failure(self, audio: Path) -> None:
        if not self._failure_path().exists():
            return
        counts = self._failure_counts()
        if counts.pop(self._failure_key(audio), None) is not None:
            self._write_failures(counts)

    def _bounded_marks(self, marks) -> list:
        # Count cap only. A mark's timestamp can be months older than the upload that
        # still needs it (a backlog, or audio kept 24 h so a later batch can mark it).
        kept = sorted({int(mark) for mark in marks
                       if isinstance(mark, (int, float)) and not isinstance(mark, bool)})
        if len(kept) > MARK_KEEP_MAX:
            kept = kept[-MARK_KEEP_MAX:]
        return kept

    def _prune_marks(self) -> None:
        path = self.store.state / "marks.json"
        marks = read_json(path, [])
        if not isinstance(marks, list):
            marks = []
        bounded = self._bounded_marks(marks)
        if bounded != marks:
            write_json_atomic(path, bounded)

    def _prune_kept_audio(self) -> None:
        directory = self.store.kept_audio
        if not directory.exists():
            return
        now = time.time()
        survivors = []
        for path in directory.glob("a-*.aac"):
            if not path.is_file():
                continue
            try:
                age = now - path.stat().st_mtime
            except OSError:
                continue
            # mtime, not the time in the filename: a marked moment from a backlog
            # is only moved here once it has been transcribed.
            if age > KEPT_AUDIO_KEEP_S:
                path.unlink(missing_ok=True)
                continue
            survivors.append((audio_start_ms(path.name) or 0, path))
        survivors.sort()
        for _, path in survivors[:max(0, len(survivors) - KEPT_AUDIO_MAX)]:
            path.unlink(missing_ok=True)

    def _prune_failures(self) -> None:
        if not self._failure_path().exists():
            return
        counts = self._failure_counts()
        kept = {}
        for key, count in counts.items():
            if not isinstance(key, str) or "/" not in key:
                continue
            batch, name = key.split("/", 1)
            if (self.store.batches / batch / name).is_file():
                kept[key] = count
        if kept != counts:
            self._write_failures(kept)

    def _housekeeping(self) -> None:
        cleanup_incoming(self.store)
        cleanup_photo_parts(self.store)
        self._prune_marks()
        self._prune_kept_audio()
        self._prune_failures()

    # ---- reading -----------------------------------------------------------------------------

    def hour_events(self, date: str, hour: str) -> list[dict]:
        directory = self.hour_dir(date, hour)
        events: list[dict] = []
        if directory.exists():
            for path in directory.glob("events-*.jsonl"):
                events.extend(read_jsonl(path))
            for path in directory.glob("speech-*.json"):
                speech = read_json(path, None)
                if not speech or not speech.get("text"):
                    continue
                for line in speech.get("segments") or [{"t": speech["t"], "text": speech["text"]}]:
                    events.append({"type": "speech", "t": line["t"], "text": line["text"]})
        events.sort(key=lambda e: (e.get("t", 0), e.get("type", "")))
        return events

    def untranscribed_count(self) -> int:
        count = 0
        for audio in self.store.batches.glob("*/a-*.aac"):
            speech = self._speech_path(audio)
            if speech is not None and not speech.exists():
                count += 1
        return count


class BackgroundWorker:
    """Runs the processor after each commit and every few minutes."""

    def __init__(self, processor: Processor, interval_s: int = 600):
        self.processor = processor
        self.interval_s = interval_s
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="processor", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def poke(self) -> None:
        self._wake.set()

    def _loop(self) -> None:
        while True:
            try:
                self.processor.run_once()
            except Exception:
                log.exception("processing failed")
            self._wake.wait(self.interval_s)
            self._wake.clear()
