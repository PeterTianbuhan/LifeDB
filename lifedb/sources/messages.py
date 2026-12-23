"""Read normalized chat exports. Keep the sender's words separate from other text."""

import json

from ..mcp_common import string_arg
from .storage import instant, now, replace_snapshot

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages(
  id TEXT PRIMARY KEY NOT NULL, sent_at TEXT NOT NULL, platform TEXT NOT NULL,
  chat_id TEXT NOT NULL, sender_id TEXT NOT NULL, sender TEXT NOT NULL,
  sender_text TEXT, quoted TEXT, quoted_sender TEXT, forwarded TEXT, unattributed TEXT);
CREATE INDEX IF NOT EXISTS by_room ON messages(platform,chat_id,sent_at,id);
CREATE INDEX IF NOT EXISTS by_time ON messages(sent_at,id);
CREATE INDEX IF NOT EXISTS by_sender ON messages(platform,sender_id,sent_at,id);
"""
IDS = ("id", "sent_at", "platform", "chat_id", "sender_id", "sender")
PARTS = ("sender_text", "quoted", "forwarded", "unattributed")
FIELDS = (*IDS, "sender_text", "quoted", "quoted_sender", "forwarded", "unattributed")


def load(path, lines):
    """Replace one complete normalized snapshot atomically. Caller controls input."""
    return replace_snapshot(path, SCHEMA, "messages", _rows(lines), now())


def _rows(lines):
    for i, line in enumerate(lines, 1):
        if isinstance(line, str) and not line.strip():
            continue
        try:
            row = json.loads(line) if isinstance(line, str) else line
            if not isinstance(row, dict) or set(row) - set(FIELDS):
                raise ValueError
            for key in IDS:
                row[key] = string_arg(row, key, required=True)
            for key in FIELDS[len(IDS) :]:
                if row.get(key) is not None and (not isinstance(row[key], str) or len(row[key]) > 100000):
                    raise ValueError
            if not any(row.get(k) for k in PARTS):
                raise ValueError
            row["sent_at"] = instant(row["sent_at"])
            yield tuple(row.get(k) for k in FIELDS)
        except (ValueError, TypeError) as e:
            raise ValueError(f"Invalid chat record on line {i}") from e
