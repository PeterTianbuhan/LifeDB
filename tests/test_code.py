"""Code Mode works with just a directory of independent SQLite indexes."""

import json
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from components.desktop import chat_export, dialogs
from experiments.queries import run
from lifedb import CodeMode, demo
from lifedb.catalog import SOURCES
from lifedb.collectors import git_history
from lifedb.sources import messages
from lifedb.stdio import handle


class LocalTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = CodeMode(self.root)

    def ask(self, code):
        return self.db.execute(code)["result"]

    def test_missing_and_broken_indexes(self):
        self.assertEqual(set(self.db.discover()["functions"]), {"sql"})
        self.assertEqual(list(self.root.iterdir()), [])
        (self.root / "messages.sqlite").write_bytes(b"not a database")
        (self.root / "album.sqlite").symlink_to(self.root / "messages.sqlite")
        status = {row["source"]: row for row in self.ask('sql("SELECT * FROM status")')["items"]}
        self.assertEqual(status["messages"]["state"], "unreadable")
        self.assertEqual(status["photos"]["state"], "missing")
        self.assertFalse(self.db.discover("photos")["tables"]["photos"]["available"])
        with self.assertRaises(ValueError):
            self.ask('sql("SELECT * FROM photos")')
        with self.assertRaises(ValueError):
            demo.create(self.root)

    def test_independent_sources(self):
        demo.create(self.root)
        old = {p: p.read_bytes() for p in self.root.iterdir()}
        info = self.db.discover("tables")["tables"]
        self.assertEqual(
            set(self.db.discover("phone")["tables"]), {k for k in info if k.startswith("phone_")}
        )
        self.assertEqual(set(self.db.discover()["functions"]), {"sql"})
        for name, item in info.items():
            if item["available"]:
                with self.subTest(table=name):
                    self.ask(f'sql("SELECT * FROM {name} LIMIT 1")')
        status = self.ask('sql("SELECT * FROM status")')["items"]
        self.assertEqual({r["source"] for r in status}, set(SOURCES))
        for row in status:
            available = row["source"] not in {"replays", "progress", "power"}
            self.assertEqual(row["state"], "ok" if available else "missing", row)
            if available:
                self.assertGreater(row["rows"], 0)
        self.assertEqual({p: p.read_bytes() for p in self.root.iterdir()}, old)

    def test_event_hours_and_time_units(self):
        demo.create(self.root)
        page = self.ask(
            'sql("SELECT m.hour,count(s.t) AS speeches FROM phone_minutes m JOIN phone_speech s USING(hour) GROUP BY m.hour")'
        )
        self.assertEqual(page["items"], [{"hour": demo.DAY + " 08", "speeches": 1}])
        self.assertEqual(
            self.ask('sql("SELECT captured.taken_ms FROM photos AS captured")')["items"][0]["taken_ms"],
            demo.ms("07:46"),
        )

    def test_attribution_context_and_join(self):
        demo.create(self.root)
        hits = self.ask(
            'sql("SELECT * FROM messages WHERE instr(coalesce(sender_text,?)||coalesce(quoted,?)||coalesce(forwarded,?),?) ORDER BY sent_at DESC",["","","","看鸟"])'
        )["items"]
        self.assertEqual([m["id"] for m in hits], ["m4", "m2", "m1"])
        self.assertTrue(hits[0]["forwarded"])
        self.assertTrue(hits[1]["quoted"])
        self.assertEqual(
            self.ask(demo.QUERY),
            [{"sender_name": "阿禾", "sender_text": hits[-1]["sender_text"], "title": "白鹭和苍鹭怎么分"}],
        )
        context = self.ask(
            'sql("SELECT m.id FROM messages m JOIN messages a USING(platform,conversation_id) WHERE a.id=? ORDER BY m.sent_at",["m2"])'
        )
        self.assertEqual([r["id"] for r in context["items"]], ["m1", "m2", "m3"])

    def test_equal_timestamps_paging_and_boundaries(self):
        record = dict(
            platform="test",
            sent_at="2026-04-08T00:01:00Z",
            chat_id="c",
            sender_id="s",
            sender="S",
            sender_text="rain",
        )

        def line(i):
            return json.dumps(dict(id=i, **record))

        path = self.root / "messages.sqlite"
        messages.load(path, map(line, "abc"))
        with self.assertRaises(sqlite3.IntegrityError):
            messages.load(path, map(line, "dd"))
        stmt = "SELECT id FROM messages WHERE sent_at >= ? ORDER BY sent_at DESC,id DESC LIMIT -1 OFFSET ?"
        at = "2026-04-08T08:01:00.000000+08:00"
        pages = [self.ask(f"sql({stmt!r},[{at!r},{i}],limit=1)") for i in range(3)]
        self.assertEqual([p["items"][0]["id"] for p in pages], ["c", "b", "a"])
        self.assertEqual([p["page"]["has_more"] for p in pages], [True, True, False])
        self.assertEqual(self.ask(f'sql("SELECT id FROM messages WHERE sent_at < ?",[{at!r}])')["items"], [])

    def test_budget_and_isolation(self):
        for code in (
            '[sql("SELECT source FROM status") for i in range(17)]',
            "messages()",
            "around(at=today)",
            "status()",
            "timeline()",
            "open('any_path')",
            "unknown_tool()",
            "'a'*25000",
            "print(42)",
        ):
            with self.subTest(code=code), self.assertRaises(ValueError):
                self.ask(code)
        self.assertEqual(self.ask("x = 1\nx"), 1)
        with self.assertRaises(ValueError):
            self.ask("x")

    def test_stdio_contract(self):
        def send(method, **params):
            return handle(self.db, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})["result"]

        self.assertEqual(send("initialize", protocolVersion="2025-06-18")["protocolVersion"], "2025-06-18")
        self.assertEqual([t["name"] for t in send("tools/list")["tools"]], ["discover", "execute"])
        self.assertTrue(send("tools/call", name="execute", arguments={"code": "messages()"})["isError"])
        data = send("tools/call", name="execute", arguments={"code": "2+3"})
        self.assertEqual(json.loads(data["content"][0]["text"])["result"], 5)

    def test_git_snapshot(self):
        project = self.root / "project"
        project.mkdir()

        def git(*args):
            subprocess.run(["git", "-C", str(project), *args], check=True, capture_output=True)

        git("init", "-q")
        git("config", "user.email", "person@example.org")
        git("config", "user.name", "Test")
        git("-c", "core.hooksPath=/dev/null", "commit", "--no-gpg-sign", "--allow-empty", "-m", "a change")
        for alias in ("one", "two", "two"):
            git_history.import_local(self.root, project, alias)
        rows = self.ask('sql("SELECT repo FROM commits WHERE mine=1")')["items"]
        self.assertEqual(sorted(r["repo"] for r in rows), ["one", "two"])

    def test_dialogs(self):
        path = self.root / "dialog.jsonl"
        event = dict(
            type="response_item",
            timestamp="2026-04-08T04:00:00Z",
            payload=dict(type="message", role="user", content="如何查昨天的记录？"),
        )
        path.write_text(json.dumps(event) + "\n", encoding="utf-8")
        for _ in range(2):
            dialogs.collect(self.root, "codex", [path])
        (tagged,) = dialogs.parse_file(path, "codex", {}, device="desk")
        self.assertEqual(tagged[1], "desk")
        hits = self.ask('sql("SELECT body AS text FROM agents WHERE role=?",["user"])')["items"]
        self.assertEqual([m["text"] for m in hits], [event["payload"]["content"]])

    def test_chat_export(self):
        source = self.root / "old.sqlite"
        with closing(sqlite3.connect(source)) as db, db:
            db.execute(
                "CREATE TABLE messages(id,platform,conversation_id,sender_id,sender_name,sent_at,message_kind,content_json)"
            )
            db.execute(
                "INSERT INTO messages VALUES('m','demo','group','x','X',?,'quote',?)",
                (
                    demo.at("10:00"),
                    json.dumps(dict(fields=dict(title=["yes"], content=["go?"], displayname=["Y"]))),
                ),
            )
        messages.load(self.root / "messages.sqlite", chat_export.export(source))
        self.assertFalse(
            self.ask('sql("SELECT id FROM messages WHERE instr(sender_text,?)",["go?"])')["items"]
        )
        item = self.ask('sql("SELECT * FROM messages WHERE instr(quoted,?)",["go?"])')["items"][0]
        self.assertEqual((item["sender_text"], item["quoted_sender"]), ("yes", "Y"))

    def test_query_strategies(self):
        stats = run(120, 1)
        self.assertEqual([s["requests"] for s in stats.values()], [3, 1, 1])
        self.assertEqual([s["page_reads"] for s in stats.values()], [3, 3, 1])


if __name__ == "__main__":
    unittest.main()
