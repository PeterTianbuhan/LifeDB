"""Small, content-free hourly index for choosing where to look next."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from .mcp_common import connect_read_only
from .runtime import day_range


def timeline(paths: dict[str, Path], day: str, sources: list | None, now: datetime, *, hourly) -> dict:
    start, end = day_range(day)
    if sources is None:
        sources = list(hourly)
    if (
        not isinstance(sources, list)
        or not sources
        or len(sources) > 64
        or any(not isinstance(name, str) or name not in hourly for name in sources)
    ):
        raise ValueError("sources must be a nonempty list selected from " + ", ".join(hourly))
    items, coverage = {}, {}
    for name in dict.fromkeys(sources):
        path = paths.get(name)
        if path is None or not path.is_file() or path.is_symlink():
            coverage[name] = {"status": "missing"}
            continue
        try:
            with closing(connect_read_only(path)) as db:
                db.execute("BEGIN")
                source = hourly[name]
                counts, info = source.hourly(db, source, start, end, now)
        except (sqlite3.Error, OSError, TypeError, ValueError, OverflowError):
            coverage[name] = {"status": "unreadable"}
            continue
        coverage[name] = {"status": "ok", **info}
        for hour, values in counts.items():
            slot = start + timedelta(hours=hour)
            items.setdefault(
                hour, {"since": slot.isoformat(), "until": (slot + timedelta(hours=1)).isoformat()}
            ).update(values)
    return {"date": day, "items": [items[h] for h in sorted(items)], "coverage": coverage}
