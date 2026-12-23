"""Let LifeDB query its own workload. Only the explicitly wrapped client records calls."""

import json
import tempfile
from pathlib import Path

from lifedb import CodeMode
from lifedb.usage import Usage, initialize
from lifedb.registry import Registry


class Measured:
    def __init__(self, client, usage):
        self.client, self.usage = client, usage

    def discover(self, query=""):
        return self.usage.measure("discover", lambda: self.client.discover(query))

    def execute(self, code):
        return self.usage.measure("execute", lambda: self.client.execute(code))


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
        path = root / "usage.sqlite"
        initialize(path)
        usage = Usage(path)
        db = Measured(CodeMode(root, registry=data, readers="messages"), usage)
        db.discover()
        results = [trial(db, mode)[0] for mode in ("pages", "program", "source")]
        params = {"word": "看鸟", "since": "2026-04-08T00:00:00+08:00"}
        results.append(db.execute(f"params={params!r}\n" + WHO)["result"])
        if not all(answer == results[0] for answer in results) or usage.dropped:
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
