"""Let LifeDB query its own workload. Only the explicitly wrapped client records calls."""

import json
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from time import perf_counter

from lifedb import CodeMode
from lifedb.mcp_common import LOCAL_TZ, json_text
from lifedb.registry import Registry

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    hour TEXT, tool TEXT, ok INTEGER, elapsed_ms REAL, readers TEXT,
    reads INTEGER, reported_rows INTEGER, has_more INTEGER, reply_bytes INTEGER
)
"""


class Measured:
    """Wrap a synchronous client with a dedicated SQLite connection owned by the host."""

    def __init__(self, client, log):
        self.client, self.log = client, log
        self.dropped = 0
        log.execute(SCHEMA)

    def discover(self, query=""):
        return self._call("discover", query)

    def execute(self, code):
        return self._call("execute", code)

    def _call(self, tool, argument):
        hour = datetime.now(LOCAL_TZ).replace(minute=0, second=0, microsecond=0).isoformat()
        start = perf_counter()
        reply = None
        try:
            reply = getattr(self.client, tool)(argument)
            return reply
        finally:
            elapsed = round((perf_counter() - start) * 1000, 2)
            self._record(hour, tool, elapsed, reply)

    def _record(self, hour, tool, elapsed, reply):
        # Never persist inputs, rows or exception text.
        try:
            stats = (None,) * 5
            if reply is not None:
                traces = reply.get("reads", [])
                stats = (
                    ",".join(sorted({r["function"] for r in traces})),
                    sum(r.get("calls", 1) for r in traces),
                    sum(r.get("rows", 0) for r in traces),
                    any(r.get("has_more") for r in traces),
                    len(json_text(reply).encode()),
                )
            with self.log:
                self.log.execute(
                    "INSERT INTO calls VALUES(?,?,?,?,?,?,?,?,?)",
                    (hour, tool, reply is not None, elapsed, *stats),
                )
        except (sqlite3.Error, KeyError, TypeError, ValueError, OverflowError):
            self.dropped += 1


def run():
    from lifedb.sources.messages import load
    from .queries import lines, trial
    from .registered import WHO

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        load(root / "messages.sqlite", lines(400))
        data = Registry(root / "data.sqlite", root)
        data.register(
            "talk", "messages.sqlite", "messages", ["sender_id", "id", "sender_text", "sent_at"], "Demo"
        )
        with closing(sqlite3.connect(root / "usage.sqlite")) as log:
            db = Measured(CodeMode(root, registry=data, readers="messages"), log)
            db.discover()
            results = [trial(db, mode)[0] for mode in ("pages", "program", "source")]
            params = {"word": "看鸟", "since": "2026-04-08T00:00:00+08:00"}
            results.append(db.execute(f"params={params!r}\n" + WHO)["result"])
            if not all(answer == results[0] for answer in results) or db.dropped:
                raise AssertionError("Different answers or incomplete measurements")

        # Only the separate, unmeasured reader can see the call log.
        audit = Registry(root / "audit.sqlite", root)
        audit.register(
            "usage",
            "usage.sqlite",
            "calls",
            ["tool", "ok", "readers", "reads", "reported_rows", "reply_bytes"],
            "Demo call costs",
        )
        query = """
            SELECT readers, reads, reported_rows, count(*) AS calls, sum(reply_bytes) AS bytes
            FROM usage WHERE tool='execute' AND ok
            GROUP BY readers, reads, reported_rows ORDER BY calls DESC, reported_rows DESC
        """
        return CodeMode(root, registry=audit).execute(f"sql({query!r})")["result"]["items"]


if __name__ == "__main__":
    print(json.dumps(run(), indent=2))
