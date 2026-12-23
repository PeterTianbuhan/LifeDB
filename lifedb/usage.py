"""Optional, host-owned Code Mode measurements. Never expose the writer to a query."""

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from time import perf_counter

from .mcp_common import LOCAL_TZ, json_text

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    hour TEXT, tool TEXT, ok INTEGER, elapsed_ms REAL, readers TEXT,
    reads INTEGER, reported_rows INTEGER, has_more INTEGER, reply_bytes INTEGER
)
"""


def initialize(path: Path):
    """Provision separately from the read path. Use a private directory."""
    if path.is_symlink():
        raise ValueError("Expected a dedicated usage database")
    with closing(sqlite3.connect(path)) as db:
        db.execute(SCHEMA)


def _stats(data):
    if data is None:
        return (None,) * 5
    traces = data.get("reads", [])
    names = {
        "sql(" + r["source"] + ")" if r["function"] == "sql" and r.get("source") else r["function"]
        for r in traces
    }
    return (
        ",".join(sorted(names)),
        sum(r.get("calls", 1) for r in traces),
        sum(r.get("rows", 0) for r in traces),
        any(r.get("has_more") for r in traces),
        len(json_text(data).encode()),
    )


class Usage:
    """One row per outer call. Short, independent transactions also work with threaded hosts."""

    def __init__(self, path: Path, *, require_marker=False):
        self.require_marker = require_marker
        self.path = path.absolute()
        self.dropped = 0

    def measure(self, tool, invoke, *, mcp=False):
        if tool not in ("discover", "execute"):
            return invoke()
        if self.require_marker and (
            self.path.parent.is_symlink() or not (self.path.parent / "enabled").is_file()
        ):
            return invoke()
        hour = datetime.now(LOCAL_TZ).replace(minute=0, second=0, microsecond=0).isoformat()
        start = perf_counter()
        reply = None
        try:
            reply = invoke()
            return reply
        finally:
            elapsed = round((perf_counter() - start) * 1000, 2)
            try:
                data = reply
                if mcp:
                    result = (reply or {}).get("result", {})
                    data = None if result.get("isError") else result.get("structuredContent")
                row = (hour, tool, data is not None, elapsed, *_stats(data))
                # Never create a missing database or wait behind a long maintenance job.
                if self.path.is_symlink():
                    raise ValueError("Invalid usage path")
                with (
                    closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=0.1)) as db,
                    db,
                ):
                    db.execute("INSERT INTO calls VALUES(?,?,?,?,?,?,?,?,?)", row)
            except (sqlite3.Error, OSError, AttributeError, KeyError, TypeError, ValueError, OverflowError):
                # A failed measurement must never change the caller's result or exception.
                self.dropped += 1


def review(path, *, scripts=None):
    """An isolated, unmetered reader. Ordinary indexes never include the call log."""
    from .code import CodeMode
    from .sql import Table

    fields = {
        "hour": "TEXT",
        "tool": "TEXT",
        "ok": "INTEGER",
        "elapsed_ms": "REAL",
        "readers": "TEXT",
        "reads": "INTEGER",
        "reported_rows": "INTEGER",
        "has_more": "INTEGER",
        "reply_bytes": "INTEGER",
    }
    return CodeMode(
        tables={"usage": Table(path, "calls", fields, "One row per tool invocation, UTC+8.")}, scripts=scripts
    )
