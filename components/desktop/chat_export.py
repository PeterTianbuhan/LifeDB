"""Convert an existing LifeDB message snapshot into the public chat format."""

import argparse
import json
from contextlib import closing
from pathlib import Path

from lifedb.mcp_common import connect_read_only


def sender_prefix(text, sender_id, chat_id):
    """Length of the WeChat group "<sender id>:\n" header the source puts before bodies."""
    for identity in (sender_id, chat_id):
        if identity and text.startswith(identity + ":\n"):
            return len(identity) + 2
    return 0


def _parts(row):
    """Never infer authorship from a display string, chat name, raw XML or media metadata."""
    try:
        data = json.loads(row["content_json"])
    except (TypeError, ValueError, RecursionError):
        data = None
    data = data if isinstance(data, dict) else {}
    body = data.get("text")
    body = body.strip() if isinstance(body, str) else ""
    body = body[sender_prefix(body, row["sender_id"], row["conversation_id"]) :]
    kind = row["message_kind"]
    if kind == "text":
        return "plain", {"sender_text": body}
    if kind in ("chat_history", "forward", "forwarded"):
        return "forward", {"forwarded": body}
    fields = data.get("fields")
    if kind == "quote" and isinstance(fields, dict):

        def first(key):
            values = fields.get(key)
            return values[0] if isinstance(values, list) and values and isinstance(values[0], str) else ""

        if first("title") or first("content"):
            return "reply", {
                "sender_text": first("title"),
                "quoted": first("content"),
                "quoted_sender": first("displayname"),
            }
    return "other", {"unattributed": body}


def export(database):
    with closing(connect_read_only(database)) as db:
        # This offline import can take longer than a bounded tool request.
        db.set_progress_handler(None, 0)
        for r in db.execute(
            "SELECT id, platform, conversation_id, sender_id, sender_name, sent_at, message_kind, content_json FROM messages WHERE sent_at IS NOT NULL AND sender_id IS NOT NULL AND sender_id != ''"
        ):
            _, parts = _parts(r)
            if any(parts.get(k) for k in ("sender_text", "quoted", "forwarded", "unattributed")):
                yield dict(
                    id=r["id"],
                    platform=r["platform"],
                    chat_id=r["conversation_id"],
                    sender_id=r["sender_id"],
                    sender=r["sender_name"] or r["sender_id"],
                    sent_at=r["sent_at"],
                    **parts,
                )


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("source", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    with args.output.open("x", encoding="utf-8") as f:
        for row in export(args.source):
            print(json.dumps(row, ensure_ascii=False), file=f)
