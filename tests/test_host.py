"""A clean CLI, a persistent MCP and the collectors agree on what a row means."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from test_bills import parse_rows, rows

from lifedb import CodeMode, demo
from lifedb.collectors.wechat_bills import update_index
from lifedb.sql import Table
from lifedb.usage import initialize, review


class HostTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.client = CodeMode(self.root)
        self.command = [sys.executable, "-B", "-m", "lifedb", "--data", str(self.root)]

    def test_default_sql_matches_demo_and_mcp_without_extra_files(self):
        answer = json.loads(subprocess.check_output(self.command + ["demo"]))
        before = set(self.root.iterdir())
        requests = [
            {"jsonrpc": "2.0", "id": idx, "method": "tools/call", "params": {"name": name, "arguments": args}}
            for idx, (name, args) in enumerate(
                [("discover", {}), ("discover", {"query": "tables"}), ("execute", {"code": demo.QUERY})]
            )
        ]
        output = subprocess.check_output(
            self.command + ["serve"], input="".join(json.dumps(r) + "\n" for r in requests).encode()
        )
        first, schema, reply = [
            json.loads(line)["result"]["structuredContent"] for line in output.splitlines()
        ]
        self.assertEqual(set(first["functions"]), {"sql"})
        self.assertEqual(schema, self.client.discover("tables"))
        self.assertEqual(answer["result"], reply["result"])
        self.assertEqual(reply["reads"], self.client.execute(demo.QUERY)["reads"])
        self.assertEqual(before, set(self.root.iterdir()))
        self.assertTrue(all(p.suffix == ".sqlite" for p in before))

    def test_repeated_exports_expose_only_latest_transaction(self):
        database = self.root / "finance.sqlite"
        bill = parse_rows(rows())
        for batch in ("a", "b"):
            update_index(database, bill, batch, "private/path", "self")
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM observations").fetchone()[0], 6)
        result = self.client.execute('sql("SELECT * FROM transactions ORDER BY occurred_at")')
        self.assertEqual(len(result["result"]["items"]), 3)
        self.assertNotIn("private/path", json.dumps(result))
        info = self.client.discover("tables")["tables"]
        self.assertFalse({"imports", "observations"} & info.keys())
        self.assertFalse({"source_hash", "account", "record_json"} & info["transactions"]["fields"].keys())
        for stmt in [
            "SELECT * FROM imports",
            "SELECT * FROM observations",
            "SELECT record_json FROM transactions",
            "SELECT source_path FROM db1.imports",
            "SELECT record_json FROM db1.observations",
        ]:
            with self.assertRaises(ValueError):
                self.client.execute(f"sql({stmt!r})")

    def test_unknown_view_cannot_replace_collector_projection(self):
        dbfile = self.root / "finance.sqlite"
        update_index(dbfile, parse_rows(rows()), "hash", "statement", "demo")
        with closing(sqlite3.connect(dbfile)) as db:
            db.executescript(
                "DROP VIEW transactions; CREATE VIEW transactions AS SELECT * FROM observations;"
            )
        with self.assertRaisesRegex(ValueError, "bill view"):
            self.client.execute('sql("SELECT count(*) AS n FROM transactions")')

    def test_new_physical_columns_and_sibling_files_are_not_inferred(self):
        demo.create(self.root)
        log = self.root / "calls.sqlite"
        initialize(log)
        with closing(sqlite3.connect(self.root / "agents.sqlite")) as db, db:
            db.execute("ALTER TABLE dialogs ADD COLUMN sensitive TEXT")
            db.execute("UPDATE dialogs SET sensitive='hidden'")
            db.execute("INSERT INTO dialogs(id,device,kind,mirror) VALUES ('mirror','desk','dialog',1)")
            db.execute("INSERT INTO dialogs(id,device,kind,mirror) VALUES ('progress','desk','progress',0)")
        answer = self.client.execute('sql("SELECT * FROM agents")')
        self.assertEqual(len(answer["result"]["items"]), 1)
        self.assertNotIn("hidden", json.dumps(answer))
        self.assertNotIn("sensitive", json.dumps(self.client.discover("agents")))
        with self.assertRaises(ValueError):
            self.client.execute('sql("SELECT * FROM calls")')
        with self.assertRaises(ValueError):
            CodeMode(log)
        self.assertEqual(set(review(log).discover("tables")["tables"]), {"usage"})
        with self.assertRaises(ValueError):
            review(log).execute('sql("SELECT id FROM messages")')

    def test_parameter_names_are_guest_data_and_cannot_change_scope(self):
        demo.create(self.root)
        db = CodeMode(self.root, scripts=self.root / "queries.sqlite")
        names = {"run": "a", "body": "b", "params": "c", "sql": "d"}
        db.save("join", '[params["run"],params["body"],params["params"],params["sql"]]', names, "Values")
        self.assertEqual(db.execute(f"api_join(**{names!r})")["result"], list(names.values()))
        with self.assertRaises(ValueError):
            db.execute('api_join(**{"run":"a"})')
        with self.assertRaises(ValueError):
            CodeMode(self.root, scripts=self.root / "messages.sqlite")

    def test_repeated_statements_and_different_requests_keep_separate_traces(self):
        demo.create(self.root)
        scripts = [
            '[sql("SELECT id FROM messages ORDER BY id LIMIT 1") for i in range(8)]',
            '[sql("SELECT amount_fen FROM transactions") for i in range(8)]',
        ]
        with ThreadPoolExecutor(max_workers=3) as pool:
            for idx, reply in enumerate(pool.map(self.client.execute, scripts * 3)):
                self.assertEqual(
                    [r["source"] for r in reply["reads"]], [("messages", "transactions")[idx % 2]] * 8
                )
        with self.assertRaisesRegex(ValueError, "budget"):
            self.client.execute('[sql("SELECT id FROM messages") for i in range(17)]')

    def test_explicit_schema_drift_is_not_an_empty_result(self):
        path = self.root / "journal.sqlite"
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE entries(id TEXT PRIMARY KEY,body TEXT)")
        client = CodeMode(tables={"notes": Table(path, "entries", {"id": "TEXT"})})
        self.assertEqual(client.execute('sql("SELECT * FROM notes")')["result"]["items"], [])
        with closing(sqlite3.connect(path)) as db:
            db.executescript("DROP TABLE entries; CREATE TABLE entries(id INTEGER,body TEXT);")
        with self.assertRaisesRegex(ValueError, "Schema changed"):
            client.execute('sql("SELECT id FROM notes")')

    def test_saved_query_across_processes(self):
        demo.create(self.root)
        script = self.root / "find.monty"
        script.write_text('sql("SELECT id FROM messages WHERE instr(sender_text,:term)",params)["items"]')
        cmd = self.command + ["--scripts", str(self.root / "scripts.sqlite")]
        subprocess.check_output(
            cmd
            + [
                "save-query",
                "find",
                "--script",
                str(script),
                "--description",
                "Original text",
                "--example",
                '{"term":"fictional"}',
            ]
        )
        out = json.loads(subprocess.check_output(cmd + ["execute", 'api_find(term="看鸟")']))
        self.assertEqual(out["result"], [{"id": "m1"}])
        self.assertNotIn("api_find", self.client.discover()["functions"])
        self.assertNotIn(b"fictional", (self.root / "scripts.sqlite").read_bytes())
