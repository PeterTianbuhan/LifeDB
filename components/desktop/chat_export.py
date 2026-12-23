"""Convert an existing LifeDB message snapshot into the public chat format."""

import argparse
import json
from contextlib import closing
from pathlib import Path

from lifedb.mcp_common import connect_read_only
from lifedb.sources.attribution import message_parts


def export(database):
    with closing(connect_read_only(database)) as db:
        # This offline import can take longer than a bounded tool request.
        db.set_progress_handler(None, 0)
        for r in db.execute(
            "SELECT id, platform, conversation_id, sender_id, sender_name, sent_at, message_kind, content_json FROM messages WHERE sent_at IS NOT NULL AND sender_id IS NOT NULL AND sender_id != ''"
        ):
            _, parts = message_parts(r)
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
