"""Read normalized chat exports. Keep the sender's words separate from other text."""

import json

from ..mcp_common import int_arg, string_arg
from . import reader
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
COLUMNS = ",".join(FIELDS)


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


def definition(string, dates):
    return reader.definition(
        "messages",
        "聊天记录",
        "Literal substring in message fields. part='sender_text' excludes quotes and forwards. "
        "Specify platform with sender_id or chat_id. id is unique across this index. "
        "Long fields are truncated for display. Use offset with id for more.",
        {
            **dates,
            **{k: string for k in ("keyword", "id", "chat_id", "platform", "sender_id")},
            "part": {"enum": list(PARTS)},
            "max_chars": {"type": "integer", "maximum": 4000},
            "offset": {"type": "integer", "minimum": 0},
        },
    )


def render(row, chars, offset=0):
    item = {k: row[k] for k in IDS}
    if row["quoted_sender"]:
        item["quoted_sender"] = row["quoted_sender"][:chars]
    for k in PARTS:
        if row[k]:
            item[k] = row[k][offset : offset + chars]
            if len(row[k]) > offset + chars:
                item["next_offset"] = offset + chars
    return item


def conditions(args):
    platform = string_arg(args, "platform")
    if not platform and (args.get("chat_id") or args.get("sender_id")):
        raise ValueError("Include platform with chat_id or sender_id")
    pairs = [(k + "=?", string_arg(args, k)) for k in ("platform", "sender_id", "chat_id", "id")]
    part = string_arg(args, "part")
    if part and part not in PARTS:
        raise ValueError("Invalid message part")
    word = string_arg(args, "keyword")
    if word:
        cols = (part,) if part else PARTS
        pairs.append(
            ("(" + " OR ".join(f"instr(lower({c}),lower(?))" for c in cols) + ")", (word,) * len(cols))
        )
    elif part:
        pairs.append((f"length({part})>?", 0))
    return pairs


def search(db, args):
    chars = int_arg(args, "max_chars", 300, 1, 4000)
    offset = int_arg(args, "offset", 0, 0, 100000)
    if offset and not args.get("id"):
        raise ValueError("offset requires a message id")
    first, last = db.execute(
        "SELECT (SELECT MIN(sent_at) FROM messages),MAX(sent_at) FROM messages"
    ).fetchone()
    return reader.page(
        db,
        args,
        name="messages",
        table="messages",
        columns=COLUMNS,
        clock="sent_at",
        identity="id",
        match=conditions(args),
        render=lambda row: render(row, chars, offset),
        coverage={"from": first, "to": last},
    )


def contexts(db, message_ids, before=3, after=3, max_chars=240):
    """Read each window in chronological order, sharing records across overlaps."""
    if (
        not isinstance(message_ids, list)
        or not 1 <= len(message_ids) <= 20
        or any(not isinstance(i, str) or not 1 <= len(i) <= 512 for i in message_ids)
    ):
        raise ValueError("Pass 1..20 message IDs")
    args = dict(before=before, after=after, max_chars=max_chars)
    chars = int_arg(args, "max_chars", 240, 1, 1000)
    windows, items, missing = {}, {}, []
    for mid in dict.fromkeys(message_ids):
        row = db.execute(f"SELECT {COLUMNS} FROM messages WHERE id=?", (mid,)).fetchone()
        if row is None:
            missing.append(mid)
            continue
        window = [mid]
        items[mid] = render(row, chars)
        for key, op, order in (("before", "<", "DESC"), ("after", ">", "ASC")):
            count = int_arg(args, key, 3, 0, 10)
            if not count:
                continue
            neighbors = []
            for r in db.execute(
                f"SELECT {COLUMNS} FROM messages WHERE platform=? AND chat_id=? "
                f"AND (sent_at,id){op}(?,?) ORDER BY sent_at {order},id {order} LIMIT ?",
                (row["platform"], row["chat_id"], row["sent_at"], mid, count),
            ):
                neighbors.append(r["id"])
                items[r["id"]] = render(r, chars)
            window = neighbors[::-1] + window if key == "before" else window + neighbors
        windows[mid] = window
    return {"windows": windows, "items": items, "missing": missing}
