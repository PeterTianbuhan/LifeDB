"""File and coverage query for each prepared index. No imports from the query host."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime

from .mcp_common import LOCAL_TZ, connect_read_only
from .sources.photos import TABLE as PHOTO_TIMES
from .sources.storage import state


@dataclass(frozen=True)
class Index:
    filename: str
    stats: str
    millis: bool = False
    checked: bool = False

    def inspect(self, path):
        if path is None or path.is_symlink() or not path.is_file():
            return {"present": False}
        try:
            with closing(connect_read_only(path)) as db:
                db.execute("BEGIN")
                rows, newest = db.execute(self.stats).fetchone()
                checked = state(db) if self.checked else None
            if self.millis and type(newest) in (int, float):
                newest = datetime.fromtimestamp(newest / 1000, LOCAL_TZ).isoformat(timespec="seconds")
            elif isinstance(newest, str):
                newest = newest[:40]
            item = dict(present=True, rows=int(rows or 0), newest=newest)
            if checked is not None:
                item["checked_at"] = checked
            return item
        except (sqlite3.Error, ValueError, OSError, TypeError, IndexError, OverflowError):
            return {"present": True, "status": "unreadable"}


SOURCES = {
    "messages": Index("messages.sqlite", "SELECT count(*),max(sent_at) FROM messages"),
    "highlights": Index("highlights.sqlite", "SELECT count(*),max(marked_ms) FROM highlights", millis=True),
    "agents": Index("agents.sqlite", "SELECT count(*),max(at) FROM dialogs WHERE kind='dialog' AND mirror=0"),
    "commits": Index("commits.sqlite", "SELECT count(*),max(committed_at) FROM commits", checked=True),
    "photos": Index("album.sqlite", f"SELECT count(*),max(captured) FROM {PHOTO_TIMES}", millis=True),
    "browsing": Index("browsing.sqlite", "SELECT count(*),max(visited_at) FROM visits"),
    "music": Index("music.sqlite", "SELECT count(*),max(played_at) FROM plays"),
    "transactions": Index("finance.sqlite", "SELECT count(*),max(occurred_at) FROM transactions"),
    "phone": Index("liferecord.sqlite", "SELECT count(*),max(t) FROM minutes", millis=True),
    "power": Index("power.sqlite", "SELECT count(*),max(at) FROM power", checked=True),
    "replays": Index(
        "replay-transcripts.sqlite",
        "SELECT count(*),max(session_at) FROM cues JOIN sessions USING(session_key)",
    ),
    "progress": Index("progress.sqlite", "SELECT count(*),max(updated_at) FROM progress", checked=True),
}
