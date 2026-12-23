import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from experiments.usage import Measured, run
from lifedb import CodeMode
from lifedb.usage import Usage, initialize


class UsageTest(unittest.TestCase):
    def test_call_boundaries_and_private_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "usage.sqlite"
            initialize(log)
            usage = Usage(log)
            with closing(sqlite3.connect(log)) as db:
                client = Measured(CodeMode(tmp), usage)
                client.discover(query="private-topic")
                self.assertEqual(client.execute(code="'private-answer'")["result"], "private-answer")
                with self.assertRaisesRegex(ValueError, "private-error"):
                    client.execute('raise ValueError("private-error")')
                self.assertEqual(
                    db.execute("SELECT tool,ok,reads FROM calls ORDER BY rowid").fetchall(),
                    [("discover", 1, 0), ("execute", 1, 0), ("execute", 0, None)],
                )
                self.assertEqual(usage.dropped, 0)
            self.assertNotIn(b"private-", log.read_bytes())
            log.unlink()
            # Losing the metrics sink must not mask the original result or exception.
            self.assertEqual(client.execute("4")["result"], 4)
            with self.assertRaisesRegex(ValueError, "expected-error"):
                client.execute('raise ValueError("expected-error")')
            self.assertEqual(usage.dropped, 2)
            self.assertFalse(log.exists())

    def test_threaded_mcp_calls_and_returned_errors(self):
        from concurrent.futures import ThreadPoolExecutor

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.sqlite"
            initialize(path)
            usage = Usage(path)
            payload = {
                "result": {
                    "structuredContent": {
                        "result": "test-body",
                        "reads": [
                            {
                                "function": "messages",
                                "calls": 2,
                                "rows": 6,
                                "has_more": True,
                                "source": "test-source",
                            }
                        ],
                    }
                }
            }
            with ThreadPoolExecutor(max_workers=3) as pool:

                def call(_):
                    return usage.measure("execute", lambda: payload, mcp=True)

                self.assertEqual(list(pool.map(call, range(6))), [payload] * 6)
            error = {"result": {"isError": True, "content": [{"text": "test-error"}]}}
            self.assertIs(usage.measure("execute", lambda: error, mcp=True), error)
            usage.measure("other", lambda: payload, mcp=True)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(
                    db.execute(
                        "SELECT count(*),sum(ok),sum(reads),sum(reported_rows),sum(has_more) FROM calls"
                    ).fetchone(),
                    (7, 6, 12, 36, 6),
                )
                self.assertIsNone(db.execute("SELECT reply_bytes FROM calls WHERE ok=0").fetchone()[0])
            self.assertNotIn(b"test-", path.read_bytes())
            self.assertEqual(usage.dropped, 0)

    def test_review_uses_isolated_sql_without_counting_itself(self):
        rows = run()
        self.assertIn("sql(messages)", {r["readers"] for r in rows})
        self.assertEqual(
            [(r["calls"], r["reads"], r["reported_rows"]) for r in rows],
            [(8, 1, 50), (1, 8, 400), (1, 2, 100), (1, 1, 7)],
        )
