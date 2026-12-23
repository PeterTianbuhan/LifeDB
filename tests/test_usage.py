import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from experiments.usage import Measured, run
from lifedb import CodeMode


class UsageTest(unittest.TestCase):
    def test_call_boundaries_and_private_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "usage.sqlite"
            with closing(sqlite3.connect(log)) as db:
                client = Measured(CodeMode(tmp), db)
                client.discover(query="private-topic")
                self.assertEqual(client.execute(code="'private-answer'")["result"], "private-answer")
                with self.assertRaisesRegex(ValueError, "private-error"):
                    client.execute('raise ValueError("private-error")')
                self.assertEqual(
                    db.execute("SELECT tool,ok,reads FROM calls ORDER BY rowid").fetchall(),
                    [("discover", 1, 0), ("execute", 1, 0), ("execute", 0, None)],
                )
                self.assertEqual(client.dropped, 0)
            self.assertNotIn(b"private-", log.read_bytes())
            # Losing the metrics sink must not mask the original result or exception.
            self.assertEqual(client.execute("4")["result"], 4)
            with self.assertRaisesRegex(ValueError, "expected-error"):
                client.execute('raise ValueError("expected-error")')
            self.assertEqual(client.dropped, 2)

    def test_review_uses_registered_sql_without_counting_itself(self):
        rows = run()
        self.assertEqual(
            [(r["calls"], r["reads"], r["reported_rows"]) for r in rows],
            [(8, 1, 50), (1, 8, 400), (1, 2, 100), (1, 1, 7)],
        )
