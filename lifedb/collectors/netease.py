"""Import an explicit offline NetEase desktop playback database copy."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3

from ..mcp_common import LOCAL_TZ, connect_read_only
from ..sources.music import ensure_schema


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, LOCAL_TZ).isoformat(timespec="seconds")


def parse_song(song: dict | None) -> dict | None:
    """One track as ``{song_id, name, artists, album, duration_seconds}``, or None when it has no id."""
    if not isinstance(song, dict) or not song.get("id"):
        return None
    artists = " / ".join(artist.get("name") or "" for artist in song.get("ar") or song.get("artists") or [])
    album = song.get("al") or song.get("album") or {}
    duration = song.get("dt") or song.get("duration")
    return {
        "song_id": str(song["id"]),
        "name": song.get("name"),
        "artists": artists or None,
        "album": album.get("name") if isinstance(album, dict) else None,
        "duration_seconds": round(duration / 1000) if duration else None,
    }


def parse_songs(songs) -> list[dict]:
    return [parsed for song in songs or [] if (parsed := parse_song(song))]


def save_songs(db: sqlite3.Connection, songs) -> None:
    """Insert parsed tracks keyed by song_id."""
    rows = [
        (
            song["song_id"],
            song.get("name"),
            song.get("artists"),
            song.get("album"),
            song.get("duration_seconds"),
        )
        for song in songs
        if song and song.get("song_id")
    ]
    if not rows:
        return
    db.executemany(
        "INSERT INTO songs VALUES(?,?,?,?,?) ON CONFLICT(song_id) DO UPDATE SET name=excluded.name, "
        "artists=excluded.artists, album=excluded.album, duration_seconds=excluded.duration_seconds",
        rows,
    )


def import_history(db, source):
    with closing(connect_read_only(source)) as local:
        local.execute("BEGIN")
        plays = local.execute(
            "SELECT resourceId, updateTime, playDuration FROM playingCount WHERE resourceType='track'"
        ).fetchall()
        tracks = local.execute("SELECT jsonStr FROM dbTrack UNION ALL SELECT jsonStr FROM historyTracks")
        save_songs(db, parse_songs(json.loads(raw) for (raw,) in tracks if raw))
    return db.executemany(
        "INSERT OR IGNORE INTO plays VALUES(?,?,?,?,?)",
        (
            (str(sid), iso(ms), "pc", "desktop_local", seconds)
            for sid, ms, seconds in plays
            if sid is not None and ms
        ),
    ).rowcount


def index(source, directory):
    path = directory / "music.sqlite"
    if path.is_symlink() or path.exists() and path.samefile(source):
        raise ValueError("Choose a separate index directory")
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        ensure_schema(db)
        return import_history(db, source)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    print(index(args.source, args.directory))
