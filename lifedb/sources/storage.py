"""Transactional replacement of reconstructible projections only."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime
from itertools import chain

from ..mcp_common import LOCAL_TZ


def instant(value):
    if not isinstance(value, str) or len(value) > 50:
        raise ValueError("Expected an ISO timestamp")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Source timestamps must include timezone")
    return parsed.astimezone(LOCAL_TZ).isoformat(timespec="microseconds")


def now():
    return datetime.now(LOCAL_TZ).isoformat(timespec="microseconds")


def state(db):
    row = db.execute("SELECT checked FROM source_info WHERE id=1").fetchone()
    if not row:
        raise ValueError("Incomplete source metadata")
    return instant(row[0])


def replace_snapshot(path, schema, table, rows, checked):
    if path.is_symlink():
        raise ValueError("Expected an index file, not a symbolic link")
    stream = iter(rows)
    first = next(stream, None)
    if first is None:
        raise ValueError("An empty snapshot cannot replace an index")
    checked = instant(checked)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=8)) as db, db:
        db.executescript(
            "BEGIN IMMEDIATE;\n"
            + schema
            + """
            CREATE TABLE IF NOT EXISTS source_info(
              id INTEGER PRIMARY KEY CHECK(id=1), checked TEXT NOT NULL);"""
        )
        last = db.execute("SELECT checked FROM source_info WHERE id=1").fetchone()
        if last and checked < instant(last[0]):
            raise ValueError("Refusing older snapshot")
        db.execute(f"DELETE FROM {table}")
        added = db.executemany(
            f"INSERT INTO {table} VALUES({','.join('?' for _ in first)})", chain((first,), stream)
        ).rowcount
        db.execute("INSERT OR REPLACE INTO source_info VALUES(1,?)", (checked,))
    return added
