"""Small, content-free hourly index for choosing where to look next."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

from .catalog import HOURLY, Source
from .mcp_common import LOCAL_TZ, connect_read_only
from .sources import phone


def day_range(value: str) -> tuple[datetime, datetime]:
    try:
        d = date.fromisoformat(value)
        if d.isoformat() != value:
            raise ValueError
        start = datetime(d.year, d.month, d.day, tzinfo=LOCAL_TZ)
        return start, start + timedelta(days=1)
    except (ValueError, TypeError, OverflowError):
        raise ValueError("date must be YYYY-MM-DD (Asia/Shanghai)") from None


def _counts(db, source: Source, start, end):
    # Only constants in the closed catalog can reach the SQL identifiers.
    name = source.name
    table, column = source.hourly
    by = f"substr({column}, 12, 2)"
    bounds = (start.isoformat(), end.isoformat())
    extra = ""
    info = {}
    if source.millis:
        # Date predicates use exact epoch milliseconds, including at midnight.
        by = f"strftime('%H', {column}/1000, 'unixepoch', '+8 hours')"
        bounds = (int(start.timestamp()) * 1000, int(end.timestamp()) * 1000)
    if name == "agents":
        extra = " AND mirror=0 AND role='user' AND kind='dialog'"
        info["unit"] = "user role, mirrors excluded"
    query = f"SELECT {by}, COUNT(*) FROM {table} WHERE {column}>=? AND {column}<?{extra} GROUP BY {by}"
    counts = {}
    for hour, count in db.execute(query, bounds):
        counts.setdefault(int(hour), {})[name] = count
    newest = db.execute(f"SELECT MAX({column}) FROM {table} WHERE {column} IS NOT NULL{extra}").fetchone()[0]
    if source.millis and newest is not None:
        newest = datetime.fromtimestamp(newest / 1000, LOCAL_TZ).isoformat()
    return counts, {**info, "newest": newest}


def _phone(db, start, end, now):
    rows = phone.summarize(db, start, end, False, phone.ms(now))
    counts = {}
    for row in rows:
        brief = {
            k: row[k]
            for k in ("recorded_minutes", "steps", "screen_minutes", "speech_lines", "notice_count")
            if k in row
        }
        for k in (
            "device_unlocks",
            "battery_first",
            "battery_last",
            "charging_last",
            "network_last",
            "vpn_last",
            "app_resumes",
        ):
            if k in row:
                brief[k] = row[k]
        if row.get("top_apps"):
            brief["top_apps"] = row["top_apps"][:3]
        if row.get("mark_count"):
            brief["marks"] = row["mark_count"]
        counts[int(row["start"][11:13])] = {"phone": brief}
    coverage = phone.coverage(db, phone.ms(now))
    return counts, {
        "newest": coverage["to"],
        "collected_at": coverage["collected_at"],
        **({"warning": coverage["warning"]} if coverage.get("warning") else {}),
    }


def timeline(paths: dict[str, Path], day: str, sources: list | None, now: datetime) -> dict:
    start, end = day_range(day)
    if sources is None:
        sources = list(HOURLY)
    if (
        not isinstance(sources, list)
        or not sources
        or len(sources) > 64
        or any(not isinstance(name, str) or name not in HOURLY for name in sources)
    ):
        raise ValueError("sources must be a nonempty list selected from " + ", ".join(HOURLY))
    items, coverage = {}, {}
    for name in dict.fromkeys(sources):
        path = paths.get(name)
        if path is None or not path.is_file() or path.is_symlink():
            coverage[name] = {"status": "missing"}
            continue
        try:
            with closing(connect_read_only(path)) as db:
                db.execute("BEGIN")
                counts, info = (
                    _phone(db, start, end, now) if name == "phone" else _counts(db, HOURLY[name], start, end)
                )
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
