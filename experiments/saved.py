"""Compare a one-off query with a reusable API. Only fictional records are used."""

import json
import tempfile
from pathlib import Path

from lifedb import CodeMode
from lifedb.mcp_common import json_text
from lifedb.sources.messages import load

from .queries import lines

# The same code runs ad hoc or as a function with named parameters.
WHO = Path(__file__).with_name("who.monty").read_text(encoding="utf8")


def run():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        load(root / "messages.sqlite", lines(400))
        db = CodeMode(root, scripts=root / "scripts.sqlite")
        params = {"word": "看鸟", "since": "2026-04-08T00:00:00+08:00"}
        inline = db.execute("params=" + repr(params) + "\n" + WHO)
        db.save("who", WHO, params, "Latest original mention per sender in this single-platform export")
        reopened = CodeMode(root, scripts=db.scripts)
        saved = reopened.execute(f"api_who(**{params!r})")
        expected = {f"u{i % 7}": f"msg-{i:06d}" for i in range(0, 400, 4)}
        if saved["result"] != inline["result"] or saved["result"] != expected:
            raise AssertionError("Answers differ")
        return {
            "senders": len(expected),
            "rows_read": saved["reads"][0]["rows"],
            "reply_bytes": len(json_text(saved).encode()),
            "same_answer": True,
        }


if __name__ == "__main__":
    print(json.dumps(run()))
