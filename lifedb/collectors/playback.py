"""Index each video's latest saved position and any matching subtitle excerpt."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path

from . import subtitles
from ..mcp_common import clip, connect_read_only
from ..sources.storage import instant, now, replace_snapshot

SCHEMA = """
CREATE TABLE IF NOT EXISTS progress (
    course_id TEXT NOT NULL, episode_id TEXT NOT NULL, course_name TEXT, session_title TEXT, session_time TEXT,
    position_seconds REAL NOT NULL, completed INTEGER NOT NULL, updated_at TEXT NOT NULL,
    excerpt TEXT, PRIMARY KEY(course_id, episode_id));
CREATE INDEX IF NOT EXISTS progress_updated ON progress(updated_at);
"""


def records(items):
    if not isinstance(items, list):
        raise ValueError("Expected a progress list")
    rows = {}
    for item in items:
        if (
            not isinstance(item, dict)
            or not {"course_id", "episode_id", "position_seconds", "completed", "updated_at"} <= item.keys()
        ):
            raise ValueError("Incomplete playback record")
        course, episode = item["course_id"], item["episode_id"]
        seconds, completed = item["position_seconds"], item["completed"]
        if not all(
            isinstance(x, str)
            and 0 < len(x) <= 128
            and x.isprintable()
            and not any(ch in x for ch in (" ", "|", "/", "\\", "?"))
            for x in (course, episode)
        ):
            raise ValueError("Invalid course or episode")
        if type(seconds) not in (float, int) or not 0 <= seconds <= 14 * 86400 or type(completed) is not bool:
            raise ValueError("Invalid playback state")
        key = subtitles.session_key(course, episode)
        if key in rows:
            raise ValueError("Duplicate playback state")
        rows[key] = dict(
            course_id=course,
            episode_id=episode,
            position_seconds=seconds,
            completed=completed,
            updated_at=instant(item["updated_at"]),
        )
    return rows


def hints(records, groups, lessons):
    """Only matched labels and a short excerpt, never a second set of progress records."""
    result = {}
    for key, row in records.items():
        lesson = lessons.get(key, {})
        extra = {
            field: lesson[field]
            for field in ("course_name", "session_time", "session_title")
            if lesson.get(field)
        }
        dirs = groups.get(key, [])
        if len(dirs) == 1 and (doc := subtitles.read_subtitles(dirs[0])):
            coverage, cues, _, _ = doc
            at = row["position_seconds"]
            near = [(a, b, t) for a, b, t in cues if b >= at - 25 and a <= at + 10]
            if near:
                extra["excerpt"] = {
                    "at": at,
                    "from": near[0][0],
                    "to": near[-1][1],
                    "coverage": coverage,
                    "text": clip(" ".join(x[2] for x in near), 480),
                }
        if extra:
            result[key] = extra
    return result


def _prior_hints(path):
    """Only for a failed catalog read. Do not carry forward positions or completion."""
    result = {}
    with closing(connect_read_only(path)) as db:
        for row in db.execute("SELECT * FROM progress"):
            key = subtitles.session_key(row["course_id"], row["episode_id"])
            hint = {k: row[k] for k in ("course_name", "session_time", "session_title")}
            if row["excerpt"]:
                hint["excerpt"] = {"at": row["position_seconds"], **json.loads(row["excerpt"])}
            result[key] = hint
    return result


def install(path, records, checked_at, *catalogs):
    # A complete empty catalog is different from an interrupted transfer.
    if any(c is None for c in catalogs):
        prior = _prior_hints(path) if path.is_file() else {}
        catalogs = (prior, *(c for c in catalogs if c is not None))
    rows = []
    for key, item in records.items():
        labels, excerpt = {}, None
        for catalog in catalogs:
            extra = catalog.get(key, {})
            for field in ("course_name", "session_time", "session_title"):
                if value := extra.get(field):
                    labels[field] = clip(value, 200)
            cue = extra.get("excerpt")
            if cue and cue.get("at") == item["position_seconds"]:
                excerpt = {k: cue[k] for k in ("from", "to", "coverage", "text")}
        rows.append(
            (
                item["course_id"],
                item["episode_id"],
                labels.get("course_name"),
                labels.get("session_title"),
                labels.get("session_time"),
                item["position_seconds"],
                item["completed"],
                item["updated_at"],
                json.dumps(excerpt, ensure_ascii=False) if excerpt else None,
            )
        )
    return replace_snapshot(path, SCHEMA, "progress", rows, checked_at)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Dedicated directory for the derived databases")
    parser.add_argument("--subtitles", type=Path, help="One account's directory of video folders")
    parser.add_argument("--progress", type=Path, help="JSON export containing a records list")
    args = parser.parse_args()
    if not args.progress and not args.subtitles:
        parser.error("Provide --progress or --subtitles")
    rows, groups, counts = {}, {}, {}
    if args.progress:
        data = subtitles.read_json(args.progress)
        if not isinstance(data, dict) or not (rows := records(data.get("records"))):
            parser.error("Expected a nonempty playback snapshot")
    if args.subtitles:
        groups = subtitles.folders([args.subtitles])
        if not groups:
            parser.error("No video folders found")
        counts = subtitles.index(args.directory / "replay-transcripts.sqlite", groups, {})
    if rows:
        counts["positions"] = install(
            args.directory / "progress.sqlite", rows, now(), hints(rows, groups, {})
        )
    print(json.dumps(counts))


if __name__ == "__main__":
    main()
