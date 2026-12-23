"""Read MediaStore metadata or a USB transfer ledger, without opening any images."""

from __future__ import annotations

from ..mcp_common import string_arg
from . import reader

# Retain versions without MediaStore dates, but do not invent timestamps from
# import time or file mtime. Invalid epochs must not disable the whole timeline.
TAKEN_MS = """CASE WHEN typeof(taken_ms)='integer' AND taken_ms BETWEEN 1 AND 253402271999999
 THEN taken_ms END"""
TABLE = f"""(SELECT version,kind,size,width,height,duration_ms,favorite,
 {TAKEN_MS} AS captured FROM photos LEFT JOIN media_metadata USING(version))"""


def definition(string, dates):
    return reader.definition(
        "photos",
        "查询相册元数据",
        "Indexed image/video versions. taken_at is the MediaStore capture date, not import time. "
        "Missing dates appear only without time bounds. No filenames, paths, coordinates or file contents.",
        {
            **dates,
            "id": string,
            "kind": {"type": "string", "enum": ["image", "video"]},
            "favorite": {"type": "boolean"},
            "dated": {"type": "boolean"},
        },
    )


def item(row):
    return {
        "id": row["version"],
        "kind": "image" if row["kind"] == "images" else row["kind"],
        "taken_at": reader.instant(row["captured"]),
        "bytes": row["size"],
        "width": row["width"],
        "height": row["height"],
        "duration_ms": row["duration_ms"],
        "favorite": bool(row["favorite"]) if row["favorite"] is not None else None,
    }


def search(db, args):
    kind = string_arg(args, "kind")
    if kind not in (None, "image", "video"):
        raise ValueError("kind must be image or video")
    match = [
        ("version=?", string_arg(args, "id")),
        ("kind=?", "images" if kind == "image" else kind),
        ("favorite=?", reader.flag(args, "favorite")),
        ("(captured IS NOT NULL)=?", reader.flag(args, "dated")),
    ]
    total, known, first, last = db.execute(
        f"SELECT COUNT(*),COUNT(captured),MIN(captured),MAX(captured) FROM {TABLE}"
    ).fetchone()
    return reader.page(
        db,
        args,
        name="photos",
        table=TABLE,
        columns="*",
        identity="version",
        clock="captured",
        millis=True,
        match=match,
        render=item,
        coverage={
            "versions": total,
            "undated": total - known,
            "from": reader.instant(first),
            "to": reader.instant(last),
        },
    )
