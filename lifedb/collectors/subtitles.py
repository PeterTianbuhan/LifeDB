"""Build replay indexes from explicit subtitle exports, without an account or a player."""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_TEXT = 10 * 1024 * 1024
MAX_CUES = 50000
MAX_CUE_CHARS = 12000
HEX_NAME = re.compile(r"^[0-9a-fA-F]{64}$")
TIME_TEXT = re.compile(r"(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}))?")

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_key TEXT PRIMARY KEY,
    attribution TEXT NOT NULL,
    teaching_course_id TEXT,
    recording_course_id TEXT,
    course_name TEXT,
    replay_id TEXT,
    episode_id TEXT,
    session_title TEXT,
    session_time TEXT,
    session_at TEXT NOT NULL,
    room TEXT,
    coverage TEXT NOT NULL,
    covered_seconds REAL,
    total_seconds REAL,
    cue_count INTEGER NOT NULL,
    content_sha256 TEXT NOT NULL,
    indexed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cues (
    session_key TEXT NOT NULL,
    idx INTEGER NOT NULL,
    start REAL NOT NULL,
    end REAL NOT NULL,
    text TEXT NOT NULL,
    PRIMARY KEY (session_key, idx)
);
"""


def session_key(course: str, video: str) -> str:
    """The export identifies a video by the course and playback IDs."""
    return hashlib.sha256(f"{course}|{video}".encode()).hexdigest()


def _sortable(value: str) -> str:
    match = TIME_TEXT.search(value or "")
    if not match:
        return ""
    clock = match.group(2) or "00:00"
    return f"{match.group(1)}T{clock}:00+08:00"


def read_json(path: Path) -> Any | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if path.is_symlink() or not path.is_file() or info.st_size > MAX_TEXT:
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _cues(document: dict) -> list[tuple[float, float, str]] | None:
    raw = document.get("cues")
    if document.get("version") != 1 or not isinstance(raw, list) or len(raw) > MAX_CUES:
        return None
    cues = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        start, end = _finite(item.get("start")), _finite(item.get("end"))
        text = item.get("text")
        if start is None or end is None or start < 0 or end <= start or not isinstance(text, str):
            return None
        text = text.strip()
        if not text or len(text) > MAX_CUE_CHARS:
            return None
        cues.append((start, end, text))
    return cues


def _coverage(document: dict) -> tuple[str, float | None, float | None]:
    progress = document.get("progress")
    if progress is None:
        return "complete", None, None
    if not isinstance(progress, dict):
        return "partial", None, None
    completed, total = _finite(progress.get("completed")), _finite(progress.get("total"))
    return "partial", completed, total


def read_subtitles(
    directory: Path,
) -> tuple[str, list[tuple[float, float, str]], float | None, float | None] | None:
    finished = directory / "subtitles.json"
    path = finished if finished.is_file() else directory / "subtitles.partial.json"
    document = read_json(path)
    if not isinstance(document, dict) or not (cues := _cues(document)):
        if path.is_file() or path.is_symlink():
            raise ValueError("Invalid or unreadable subtitle file")
        return None
    kind, completed, total = _coverage(document)
    return ("partial" if path != finished else kind), cues, completed, total


def _content_hash(
    kind: str, completed: float | None, total: float | None, cues: list[tuple[float, float, str]]
) -> str:
    payload = {
        "coverage": kind,
        "completed": completed,
        "total": total,
        "cues": [[round(start, 3), round(end, 3), text] for start, end, text in cues],
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def folders(accounts):
    """Group equivalent exports without including account or directory names in the index."""
    groups = {}
    for account in accounts:
        if not account.is_dir() or account.is_symlink():
            continue
        for folder in account.iterdir():
            if HEX_NAME.fullmatch(folder.name) and folder.is_dir() and not folder.is_symlink():
                groups.setdefault(folder.name.lower(), []).append(folder)
    return groups


def _sessions(groups, lessons):
    for key, directories in groups.items():
        for directory in sorted(directories, key=lambda d: d.stat().st_mtime_ns, reverse=True):
            loaded = read_subtitles(directory)
            if loaded is not None:
                break
        else:
            continue
        kind, cues, completed, total = loaded
        lesson = lessons.get(key, {})
        yield {
            "session_key": key,
            "attribution": "known" if key in lessons else "unknown",
            "session_at": _sortable(lesson.get("session_time", "")),
            **{name: lesson.get(name) or None for name in LABELS},
            "coverage": kind,
            "covered_seconds": completed,
            "total_seconds": total,
            "cues": cues,
            "content_sha256": _content_hash(kind, completed, total, cues),
        }


LABELS = (
    "teaching_course_id",
    "recording_course_id",
    "course_name",
    "replay_id",
    "episode_id",
    "session_title",
    "session_time",
    "room",
)


def index(database: Path, groups: dict, lessons: dict) -> dict[str, int]:
    """Reconcile a complete snapshot of the input directories, keeping unchanged cues."""
    sessions = list(_sessions(groups, lessons))
    if database.is_symlink():
        raise ValueError("Expected an index file")
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.executescript(SCHEMA)
        meta = ("attribution", *LABELS, "session_at")
        connection.execute("BEGIN IMMEDIATE")
        existing = {
            row[0]: (row[1], row[2:])
            for row in connection.execute(
                "SELECT session_key, content_sha256, " + ", ".join(meta) + " FROM sessions"
            )
        }
        seen = set()
        columns = (
            "session_key",
            *meta,
            "coverage",
            "covered_seconds",
            "total_seconds",
            "cue_count",
            "content_sha256",
            "indexed_at",
        )
        insert = f"INSERT OR REPLACE INTO sessions({','.join(columns)}) VALUES({','.join(':' + c for c in columns)})"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for session in sessions:
            key = session["session_key"]
            seen.add(key)
            stored = existing.get(key)
            if stored and stored[0] == session["content_sha256"]:
                # Cue bytes can stay while a later catalogue resolves, or drops, the lesson.
                current = tuple(session[name] for name in meta)
                if current != stored[1]:
                    connection.execute(
                        "UPDATE sessions SET "
                        + ", ".join(f"{name}=?" for name in meta)
                        + ", indexed_at=? WHERE session_key=?",
                        (*current, now, key),
                    )
                continue
            connection.execute("DELETE FROM cues WHERE session_key=?", (key,))
            connection.execute(insert, dict(session, cue_count=len(session["cues"]), indexed_at=now))
            connection.executemany(
                "INSERT INTO cues(session_key,idx,start,end,text) VALUES (?,?,?,?,?)",
                ((key, index, start, end, text) for index, (start, end, text) in enumerate(session["cues"])),
            )
        stale = [key for key in existing if key not in seen]
        if stale:
            connection.executemany("DELETE FROM cues WHERE session_key=?", ((key,) for key in stale))
            connection.executemany("DELETE FROM sessions WHERE session_key=?", ((key,) for key in stale))
    counts = {
        "sessions": len(sessions),
        "cues": sum(len(item["cues"]) for item in sessions),
        "unknown": sum(item["attribution"] == "unknown" for item in sessions),
        "partial": sum(item["coverage"] == "partial" for item in sessions),
    }
    return counts
